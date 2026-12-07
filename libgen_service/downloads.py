"""Resumable download jobs used by the local web UI.

The browser download stays available, but a flaky connection can kill it for
good.  These jobs download into ``Settings.download_dir`` on the machine that
runs the service, keep a hidden ``.part`` file between attempts and ask the
CDN for the remaining bytes with ``Range`` when resuming.
"""

from __future__ import annotations

import re
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .api import LibgenAPI
from .errors import InvalidInput, LibgenError
from .parsers import sanitize_filename

MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
TERMINAL = {"done", "error"}


@dataclass
class DownloadJob:
    """Progress of one resumable download, polled by the web UI."""

    id: str
    md5: str
    filename: str = ""
    status: str = "queued"
    stage: str = "queued"
    progress: float = 0.0
    downloaded: int = 0
    total: int = 0
    attempts: int = 0
    resumed_from: int = 0
    retry_delay: int = 0
    detail: str = ""
    path: str = ""
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update(self, **fields: Any) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)
            self.updated_at = time.time()

    def fail(self, message: str) -> None:
        self.update(status="error", stage="error", error=message)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "md5": self.md5,
                "filename": self.filename,
                "status": self.status,
                "stage": self.stage,
                "progress": max(0.0, min(1.0, float(self.progress))),
                "downloaded": int(self.downloaded),
                "total": int(self.total),
                "attempts": int(self.attempts),
                "resumed_from": int(self.resumed_from),
                "retry_delay": int(self.retry_delay),
                "detail": self.detail,
                "path": self.path,
                "error": self.error,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }

    @classmethod
    def create(cls, md5: str, filename: str = "") -> "DownloadJob":
        return cls(id=uuid.uuid4().hex, md5=md5, filename=filename)


class DownloadManager:
    """Owns background download jobs and keeps them idempotent per MD5."""

    def __init__(self, api: LibgenAPI, destination: Path | None = None) -> None:
        self.api = api
        self.destination = Path(
            destination or api.settings.download_dir
        ).expanduser()
        self.jobs: dict[str, DownloadJob] = {}
        self.lock = threading.Lock()

    def start(self, md5: str, filename: str = "") -> tuple[DownloadJob, bool]:
        """Start a job, or return the running one for the same file.

        The boolean tells the caller whether a new job was created so the HTTP
        layer can answer ``202`` for a new download and ``200`` for a poll.
        """
        md5 = (md5 or "").strip().lower()
        if not MD5_RE.match(md5):
            raise InvalidInput("MD5 must be 32 hexadecimal characters")
        filename = (filename or "").strip()
        if filename:
            # The name comes from the browser, so strip any path components
            # before it is joined with the download directory.
            filename = sanitize_filename(filename)
        with self.lock:
            self._prune_locked()
            for job in self.jobs.values():
                if job.md5 == md5 and job.status in {"queued", "running"}:
                    return job, False
            job = DownloadJob.create(md5, filename)
            self.jobs[job.id] = job
        thread = threading.Thread(
            target=self._run,
            args=(job,),
            name=f"download-{job.id[:8]}",
            daemon=True,
        )
        thread.start()
        return job, True

    def get(self, job_id: str) -> DownloadJob | None:
        with self.lock:
            return self.jobs.get(job_id)

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        job = self.get(job_id)
        return job.snapshot() if job is not None else None

    def _prune_locked(self) -> None:
        now = time.time()
        for job_id, job in list(self.jobs.items()):
            if job.status in TERMINAL and now - job.updated_at > 6 * 3600:
                del self.jobs[job_id]
        if len(self.jobs) >= 200:
            finished = sorted(
                (job for job in self.jobs.values() if job.status in TERMINAL),
                key=lambda job: job.created_at,
            )
            for job in finished[: len(self.jobs) - 100]:
                self.jobs.pop(job.id, None)

    def _run(self, job: DownloadJob) -> None:
        try:
            try:
                info: dict[str, Any] = self.api.file(job.md5)
            except LibgenError:
                # Metadata is nice for a friendly filename/size, but the CDN
                # stream is enough to download the file.
                info = {}
            total = int(info.get("size") or 0)
            raw_name = job.filename or str(info.get("filename") or "")
            filename = sanitize_filename(raw_name) if raw_name else ""
            job.update(
                status="running",
                stage="connecting",
                progress=0.01,
                filename=filename,
                total=total,
            )
            first = [True]

            def on_progress(done: int, total_hint: int) -> None:
                total_now = int(total_hint or total or 0)
                if first[0]:
                    job.update(resumed_from=int(done), total=total_now)
                    first[0] = False
                fraction = (done / total_now) if total_now else 0.0
                job.update(
                    stage="downloading",
                    progress=0.02 + 0.96 * min(1.0, fraction),
                    downloaded=int(done),
                    total=total_now,
                    retry_delay=0,
                    detail="",
                    error=None,
                )

            def on_retry(attempt: int, message: str, delay: int) -> None:
                # The next attempt may start from a different byte (or from
                # zero), so refresh ``resumed_from`` on its first callback.
                first[0] = True
                job.update(
                    stage="retrying",
                    attempts=int(attempt),
                    retry_delay=int(delay),
                    detail=message[:300],
                )

            target = self.destination
            if filename and Path(filename).suffix:
                # A suffixless name would be treated as a directory by
                # ``download_to``; let the CDN's own filename win instead.
                target = self.destination / filename
            result = self.api.download_to(
                job.md5,
                target,
                progress=on_progress,
                resume=True,
                attempts=max(1, int(self.api.settings.download_attempts)),
                on_retry=on_retry,
            )
            size = int(result.get("size") or 0)
            job.update(
                status="done",
                stage="done",
                progress=1.0,
                downloaded=size,
                total=size or job.total,
                path=str(result.get("path") or ""),
                filename=str(result.get("filename") or job.filename),
                retry_delay=0,
                detail="",
                error=None,
            )
        except LibgenError as exc:
            job.fail(str(exc))
        except Exception:  # noqa: BLE001 - keep the job pollable
            traceback.print_exc()
            job.fail("Internal error while downloading the file")

    def close(self) -> None:
        """Jobs are daemon threads; nothing to stop on shutdown."""
