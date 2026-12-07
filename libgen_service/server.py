"""Local HTTP service: JSON API + a clean web UI.

The browser only ever talks to this process.  Downloads are streamed through
it, so advertising interstitials and redirect chains never reach the client.
"""

from __future__ import annotations

import html
import json
import mimetypes
import re
import tempfile
import threading
import time
import traceback
import webbrowser
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, quote, unquote, urlparse

from .api import DownloadStream, LibgenAPI
from .downloads import DownloadManager
from .errors import (
    DownloadError,
    FileUnavailable,
    InvalidInput,
    LibgenError,
    LibgenUnavailable,
    NotFound,
    TelegramError,
    TelegramNotConfigured,
)
from .infra import InfraMonitor, build_download_chain
from .parsers import sanitize_filename
from .telegram import TelegramClient, TelegramJob, build_caption

WEB_DIR = Path(__file__).resolve().parent / "web"
INDEX_FILE = WEB_DIR / "index.html"


class LibgenServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        api: LibgenAPI,
        infra: InfraMonitor | None = None,
    ) -> None:
        super().__init__(address, LibgenRequestHandler)
        self.api = api
        self.infra = infra
        self.downloads = DownloadManager(api)
        self.telegram: TelegramClient | None = None
        self.telegram_jobs: dict[str, TelegramJob] = {}
        self.telegram_jobs_lock = threading.Lock()

    def server_close(self) -> None:
        monitor = self.infra
        if monitor is not None:
            try:
                close = getattr(monitor, "close", None)
                if callable(close):
                    close()
                else:
                    monitor.stop()
            except Exception:  # noqa: BLE001 - shutdown must stay clean
                pass
        telegram = self.telegram
        if telegram is not None:
            try:
                telegram.close()
            except Exception:  # noqa: BLE001 - shutdown must stay clean
                pass
        super().server_close()

    # -------------------------------------------------------------- telegram
    def start_telegram_job(self, md5: str, edition_id: str = "") -> TelegramJob:
        """Create a background publication job and return it immediately."""
        job = TelegramJob.create(md5, edition_id)
        with self.telegram_jobs_lock:
            self._prune_telegram_jobs_locked()
            self.telegram_jobs[job.id] = job
        thread = threading.Thread(
            target=self._run_telegram_job,
            args=(job,),
            name=f"telegram-{job.id[:8]}",
            daemon=True,
        )
        thread.start()
        return job

    def telegram_job(self, job_id: str) -> TelegramJob | None:
        with self.telegram_jobs_lock:
            return self.telegram_jobs.get(job_id)

    def _prune_telegram_jobs_locked(self) -> None:
        now = time.time()
        for job_id, job in list(self.telegram_jobs.items()):
            if job.status in {"done", "error"} and now - job.updated_at > 3600:
                del self.telegram_jobs[job_id]
        if len(self.telegram_jobs) >= 200:
            finished = sorted(
                (
                    job
                    for job in self.telegram_jobs.values()
                    if job.status in {"done", "error"}
                ),
                key=lambda job: job.created_at,
            )
            for job in finished[: len(self.telegram_jobs) - 100]:
                self.telegram_jobs.pop(job.id, None)

    def _run_telegram_job(self, job: TelegramJob) -> None:
        client = TelegramClient(self.api.settings)
        try:
            job.update(status="running", stage="preparing", progress=0.01)
            info = self.api.file(job.md5)
            editions = info.get("editions") or []
            if job.edition_id:
                chosen = next(
                    (
                        item
                        for item in editions
                        if str(item.get("edition_id") or "") == job.edition_id
                    ),
                    None,
                )
                if chosen is not None:
                    info = {**info, "editions": [chosen]}

            download_total = int(info.get("size") or 0)
            client.check_size(download_total)

            def on_download(done: int, total: int) -> None:
                total = int(total or download_total or 0)
                fraction = (done / total) if total else 0.0
                job.update(
                    stage="downloading",
                    progress=0.02 + 0.55 * fraction,
                    download_done=int(done),
                    download_total=total,
                )

            job.update(
                stage="downloading",
                progress=0.02,
                download_done=0,
                download_total=download_total,
            )
            with tempfile.TemporaryDirectory(
                prefix="libgen-telegram-"
            ) as workdir:
                downloaded = self.api.download_to(
                    job.md5, workdir, progress=on_download
                )
                path = Path(downloaded["path"])
                size = int(downloaded.get("size") or 0)
                client.check_size(size)
                job.update(
                    stage="downloading",
                    progress=0.57,
                    download_done=size,
                    download_total=size or download_total,
                )

                caption = build_caption(info)
                job.update(stage="card", progress=0.60)

                cover: bytes | None = None
                cover_type = "image/jpeg"
                try:
                    cover, cover_type = self.api.cover(
                        job.md5, info.get("libgen_id")
                    )
                except LibgenError:
                    cover = None

                card: dict[str, Any] | None = None
                if cover:
                    def on_photo(done: int, total: int) -> None:
                        fraction = (done / total) if total else 0.0
                        job.update(
                            stage="card", progress=0.60 + 0.08 * fraction
                        )

                    try:
                        card = client.send_photo(
                            cover,
                            caption=caption,
                            filename=f"{job.md5}.jpg",
                            content_type=cover_type or "image/jpeg",
                            progress=on_photo,
                        )
                    except TelegramError:
                        # A broken cover must not block the book itself.
                        card = None

                job.update(
                    stage="uploading",
                    progress=0.68,
                    upload_done=0,
                    upload_total=size,
                )

                def on_upload(done: int, total: int) -> None:
                    total = int(total or size or 0)
                    fraction = (done / total) if total else 0.0
                    job.update(
                        stage="uploading",
                        progress=0.68 + 0.31 * fraction,
                        upload_done=int(done),
                        upload_total=total,
                    )

                sent = client.send_document(
                    path,
                    caption="" if card else caption,
                    progress=on_upload,
                )
                job.update(
                    stage="uploading",
                    progress=0.99,
                    upload_done=size,
                    upload_total=size,
                )
                result: dict[str, Any] = {
                    "ok": True,
                    "md5": job.md5,
                    "filename": downloaded.get("filename") or path.name,
                    "size": size,
                    **sent,
                }
                if card:
                    result["card"] = card
                job.update(status="done", stage="done", progress=1.0, result=result)
        except (TelegramError, LibgenError) as exc:
            job.fail(str(exc))
        except Exception:  # noqa: BLE001 - keep the job pollable
            traceback.print_exc()
            job.fail("Internal error while publishing to Telegram")
        finally:
            client.close()


class LibgenRequestHandler(BaseHTTPRequestHandler):
    server_version = "LibgenService/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- HTTP verbs
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    # ---------------------------------------------------------------- routing
    def _dispatch(self, method: str) -> None:
        started = time.monotonic()
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query, keep_blank_values=True)
        status = 200
        try:
            status = self._route(method, path, query)
        except InvalidInput as exc:
            status = self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except NotFound as exc:
            status = self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except TelegramNotConfigured as exc:
            status = self._send_json(
                {"error": str(exc), "configured": False}, HTTPStatus.CONFLICT
            )
        except TelegramError as exc:
            status = self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
        except (LibgenUnavailable, DownloadError) as exc:
            status = self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
        except LibgenError as exc:
            status = self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            status = 499
        except Exception:  # pragma: no cover - last-resort safety net
            traceback.print_exc()
            status = self._send_json(
                {"error": "Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR
            )
        elapsed = (time.monotonic() - started) * 1000
        self.log_message("%s %s -> %s (%.0f ms)", method, parsed.path, status, elapsed)

    def _route(self, method: str, path: str, query: dict[str, list[str]]) -> int:
        if path in ("/", "/index.html"):
            return self._serve_index()
        if path == "/favicon.ico":
            return self._send_bytes(b"", "image/x-icon", HTTPStatus.NO_CONTENT)
        if path == "/api/health":
            return self._send_json(self.server.api.health())
        if path == "/api/downloads":
            if method == "POST":
                return self._start_download()
            return self._send_json(
                {"error": "Method not allowed"}, HTTPStatus.METHOD_NOT_ALLOWED
            )
        if path.startswith("/api/downloads/"):
            parts = path[len("/api/downloads/") :].split("/")
            if len(parts) == 1 and parts[0]:
                return self._download_job(parts[0])
            if len(parts) == 2 and parts[0] and parts[1] == "file":
                return self._serve_download_file(parts[0])
            raise NotFound("Unknown download endpoint")
        if path.startswith("/api/telegram/jobs/"):
            return self._telegram_job(path.rsplit("/", 1)[-1])
        if path == "/api/telegram":
            if method == "POST":
                return self._telegram_repost()
            return self._send_json(self._telegram_client().status())
        if path == "/api/infra":
            return self._infra(query)
        if path == "/api/mirrors":
            probe = self._flag(query, "probe")
            return self._send_json({"mirrors": self.server.api.mirrors(probe=probe)})
        if path == "/api/search":
            return self._search(query)
        if path.startswith("/api/book/"):
            edition_id = path.rsplit("/", 1)[-1]
            book = self.server.api.book(edition_id)
            return self._send_json(book.to_dict(detailed=True))
        if path.startswith("/api/file/"):
            md5 = path.rsplit("/", 1)[-1]
            return self._send_json(self.server.api.file(md5))
        if path.startswith("/api/resolve/"):
            md5 = path.rsplit("/", 1)[-1]
            info = self.server.api.resolve(md5)
            return self._send_json(
                {"md5": info["md5"], "url": info["url"], "mirror": info.get("mirror")}
            )
        if path.startswith("/api/availability/"):
            md5 = path.rsplit("/", 1)[-1]
            return self._send_json(self.server.api.check_availability(md5))
        if path.startswith("/api/cover/"):
            md5 = path.rsplit("/", 1)[-1]
            return self._cover(md5, self._one(query, "libgen_id"))
        if path == "/api/download" or path.startswith("/api/download/"):
            if method == "HEAD":
                return self._send_json(
                    {"error": "HEAD is not supported for downloads"},
                    HTTPStatus.METHOD_NOT_ALLOWED,
                )
            if method != "GET":
                return self._send_json(
                    {"error": "Method not allowed"},
                    HTTPStatus.METHOD_NOT_ALLOWED,
                )
            if path == "/api/download":
                md5 = self._one(query, "md5") or ""
                return self._download(md5)
            return self._download(path.rsplit("/", 1)[-1])
        return self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    # ------------------------------------------------------------------ pages
    def _serve_index(self) -> int:
        try:
            body = INDEX_FILE.read_bytes()
        except OSError:
            return self._send_json(
                {"error": "Web UI files are missing"}, HTTPStatus.INTERNAL_SERVER_ERROR
            )
        return self._send_bytes(
            body,
            "text/html; charset=utf-8",
            HTTPStatus.OK,
            cache="no-cache",
        )

    # --------------------------------------------------------------- telegram
    def _telegram_client(self) -> TelegramClient:
        client = getattr(self.server, "telegram", None)
        if client is None:
            client = TelegramClient(self.server.api.settings)
            self.server.telegram = client
        return client

    def _telegram_job(self, job_id: str) -> int:
        job = self.server.telegram_job(job_id)
        if job is None:
            raise NotFound(f"Telegram job {job_id} was not found")
        return self._send_json(job.snapshot())

    def _telegram_repost(self) -> int:
        payload = self._read_json()
        md5 = str(payload.get("md5") or "").strip().lower()
        edition_id = str(payload.get("edition_id") or "").strip()
        if not md5:
            raise InvalidInput("Missing 'md5' in the request body")

        client = TelegramClient(self.server.api.settings)
        try:
            if not client.configured:
                raise TelegramNotConfigured(
                    "Telegram is not configured: set LIBGEN_TELEGRAM_TOKEN and "
                    "LIBGEN_TELEGRAM_CHAT"
                )
            # Fail fast on a malformed channel link instead of starting a job.
            client.chat
        finally:
            client.close()

        job = self.server.start_telegram_job(md5, edition_id)
        return self._send_json(
            {"ok": True, "job": job.snapshot()},
            HTTPStatus.ACCEPTED,
        )

    # -------------------------------------------------------------- downloads
    def _start_download(self) -> int:
        payload = self._read_json()
        md5 = str(payload.get("md5") or "").strip().lower()
        filename = str(payload.get("filename") or "").strip()
        if not md5:
            raise InvalidInput("Missing 'md5' in the request body")
        job, created = self.server.downloads.start(md5, filename)
        return self._send_json(
            {"ok": True, "job": job.snapshot()},
            HTTPStatus.ACCEPTED if created else HTTPStatus.OK,
        )

    def _download_job(self, job_id: str) -> int:
        snapshot = self.server.downloads.snapshot(job_id)
        if snapshot is None:
            raise NotFound(f"Download job {job_id} was not found")
        return self._send_json(snapshot)

    def _serve_download_file(self, job_id: str) -> int:
        job = self.server.downloads.get(job_id)
        if job is None:
            raise NotFound(f"Download job {job_id} was not found")
        if job.status != "done" or not job.path:
            raise InvalidInput("This download is not finished yet")
        path = Path(job.path)
        if not path.is_file():
            raise NotFound("The downloaded file is no longer on disk")
        return self._send_local_file(path, sanitize_filename(job.filename or path.name))

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            raise InvalidInput("Invalid Content-Length") from None
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise InvalidInput("Request body is too large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise InvalidInput("Request body must be valid JSON") from None
        if not isinstance(data, dict):
            raise InvalidInput("Request body must be a JSON object")
        return data

    # --------------------------------------------------------------- endpoints
    def _infra(self, query: dict[str, list[str]]) -> int:
        monitor = self.server.infra
        if monitor is None:
            monitor = InfraMonitor(
                self.server.api.settings,
                self.server.api.cache,
                client=self.server.api.client,
            )
            self.server.infra = monitor
        report = monitor.report(
            refresh=self._flag(query, "refresh"),
            dumps=self._flag(query, "dumps"),
        )
        stats = self.server.api.download_stats()
        report["stats"] = stats
        report["chain"] = build_download_chain(self.server.api.settings, stats)
        return self._send_json(report)

    def _search(self, query: dict[str, list[str]]) -> int:
        q = (self._one(query, "q") or "").strip()
        if not q:
            raise InvalidInput("Missing query parameter 'q'")
        page = self._int(query, "page", 1)
        per_page = self._int(query, "per_page", 20)
        year_from = self._int(query, "year_from", None)
        year_to = self._int(query, "year_to", None)
        result = self.server.api.search(
            q,
            mode=self._one(query, "mode") or "auto",
            topic=self._one(query, "topic") or "all",
            ext=self._one(query, "ext"),
            lang=self._one(query, "lang"),
            year_from=year_from,
            year_to=year_to,
            sort=self._one(query, "sort") or "relevance",
            page=page,
            per_page=per_page,
        )
        return self._send_json(result.to_dict())

    def _cover(self, md5: str, libgen_id: str | None) -> int:
        try:
            data, content_type = self.server.api.cover(md5, libgen_id)
        except NotFound:
            # A 404 lets the UI draw its own typographic placeholder instead
            # of shipping a generic image.
            return self._send_bytes(
                b"",
                "image/svg+xml",
                HTTPStatus.NOT_FOUND,
                cache="public, max-age=60",
            )
        return self._send_bytes(
            data, content_type, HTTPStatus.OK, cache="public, max-age=604800"
        )

    def _range_start(self) -> int:
        """Parse a single ``Range: bytes=START-`` header.

        Multi-range requests and malformed values return ``0`` so the client
        receives the whole file instead of a broken partial response.
        """
        raw = (self.headers.get("Range") or "").strip()
        if not raw:
            return 0
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", raw, re.IGNORECASE)
        if not match:
            return 0
        return int(match.group(1))

    def _download(self, md5: str) -> int:
        headers_sent = False
        start = self._range_start()
        try:
            if start:
                opener = self.server.api.open_download(md5, offset=start)
            else:
                opener = self._open_with_fallback(md5)
            with opener as stream:
                filename = stream.filename
                ascii_name = filename.encode("ascii", "replace").decode("ascii")
                ascii_name = ascii_name.replace('"', "_")

                disposition = (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{quote(filename)}"
                )
                total = int(stream.size or 0)
                offset = int(getattr(stream, "offset", 0) or 0)
                if start and offset == start:
                    if total > start:
                        status = HTTPStatus.PARTIAL_CONTENT
                        content_length = total - start
                        content_range = f"bytes {start}-{total - 1}/{total}"
                    else:
                        # The mirror has no bytes left after ``start``.
                        self.send_response(
                            HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
                        )
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Accept-Ranges", "bytes")
                        self.end_headers()
                        return int(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                else:
                    # A mirror ignored Range: send the whole file so the
                    # client can restart instead of receiving a spliced body.
                    status = HTTPStatus.OK
                    content_length = total
                    content_range = ""
                    start = 0

                self.send_response(status)
                self.send_header("Content-Type", stream.content_type)
                self.send_header("Content-Disposition", disposition)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Accept-Ranges", "bytes")
                if content_range:
                    self.send_header("Content-Range", content_range)
                if content_length:
                    self.send_header("Content-Length", str(content_length))
                else:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                headers_sent = True
                for chunk in stream.chunks():
                    self.wfile.write(chunk)
            return int(status)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return 499
        except FileUnavailable:
            if headers_sent:
                self.close_connection = True
                return 500
            return self._download_error_page(
                md5,
                HTTPStatus.NOT_FOUND,
                "Файл недоступен",
                "Запись есть в каталоге, но самого файла нет на зеркалах "
                "Libgen. Попробуйте другое издание или другой формат — "
                "или поищите книгу во внешних каталогах.",
                links=self._external_links(md5),
            )
        except (InvalidInput, NotFound) as exc:
            if headers_sent:
                self.close_connection = True
                return 500
            if isinstance(exc, InvalidInput):
                # Let the dispatcher map this to a JSON 400 response.
                raise
            return self._download_error_page(
                md5,
                HTTPStatus.NOT_FOUND,
                "Файл не найден",
                "Этого файла нет в каталоге. Возможно, ссылка устарела.",
            )
        except LibgenError as exc:
            if headers_sent:
                self.close_connection = True
                return 500
            return self._download_error_page(
                md5,
                HTTPStatus.BAD_GATEWAY,
                "Не удалось скачать файл",
                "Зеркала Libgen не ответили. Попробуйте ещё раз через минуту.",
                detail=str(exc),
            )

    @contextmanager
    def _open_with_fallback(self, md5: str) -> Iterator[DownloadStream]:
        """Open a file, falling back to another file of the same edition.

        Libgen keeps metadata even when the underlying file is gone.  When
        that happens we try the other copies of the same book before giving
        up, so a dead MD5 does not fail the whole download.
        """
        try:
            with self.server.api.open_download(md5) as stream:
                yield stream
            return
        except FileUnavailable:
            pass
        for candidate in self._sibling_md5s(md5):
            try:
                with self.server.api.open_download(candidate) as stream:
                    self.server.api.note_sibling_fallback(md5)
                    yield stream
                return
            except FileUnavailable:
                continue
        raise FileUnavailable("No copy of this file is available on Libgen")

    def _sibling_md5s(self, md5: str) -> list[str]:
        try:
            info = self.server.api.file(md5)
        except LibgenError:
            return []
        seen: list[str] = []
        for edition in info.get("editions") or []:
            for item in edition.get("files") or []:
                candidate = str(item.get("md5") or "").lower()
                if candidate and candidate != md5 and candidate not in seen:
                    seen.append(candidate)
        return seen

    def _external_links(self, md5: str) -> list[tuple[str, str]]:
        """Best-effort links to external catalogues for a dead file."""
        links = [
            ("Anna's Archive", f"https://annas-archive.org/md5/{md5}"),
        ]
        try:
            info = self.server.api.file(md5)
        except LibgenError:
            info = {}
        book = ((info.get("editions") or [{}])[0]) if info else {}
        raw_isbn = book.get("isbn") or []
        if isinstance(raw_isbn, str):
            raw_isbn = re.split(r"[;,\s]+", raw_isbn)
        isbn = ""
        for value in raw_isbn:
            digits = "".join(ch for ch in str(value) if ch.isdigit() or ch in "Xx")
            if len(digits) in (10, 13):
                isbn = digits
                break
        if isbn:
            links.append(
                (
                    "Internet Archive",
                    f"https://archive.org/search?and%5B%5D=identifier%3A{quote(isbn)}",
                )
            )
        elif book.get("title"):
            query = quote(f"{book['title']} {book.get('author') or ''}".strip())
            links.append(
                ("Internet Archive", f"https://archive.org/search?query={query}")
            )
        return links

    def _download_error_page(
        self,
        md5: str,
        status: int,
        title: str,
        message: str,
        *,
        detail: str | None = None,
        links: list[tuple[str, str]] | None = None,
    ) -> int:
        detail_html = (
            f'<pre class="detail">{html.escape(detail)}</pre>' if detail else ""
        )
        extra_links = "".join(
            f'<a href="{html.escape(url, quote=True)}" rel="noopener" target="_blank">'
            f"{html.escape(label)} &#8599;</a>"
            for label, url in (links or [])
        )
        body = f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} — Libgen</title>
<style>
  :root {{ --ink:#111; --paper:#fff; --red:#e1000f; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
    background:var(--paper); color:var(--ink); padding:24px;
    font:16px/1.5 Helvetica,Arial,sans-serif; }}
  main {{ width:100%; max-width:640px; border-top:2px solid var(--ink);
    padding-top:24px; }}
  .eyebrow {{ margin:0 0 28px; font-size:11px; letter-spacing:.16em;
    text-transform:uppercase; color:#666; }}
  .eyebrow b {{ color:var(--red); font-weight:700; }}
  h1 {{ margin:0 0 16px; font-size:clamp(32px,7vw,56px); line-height:.95;
    letter-spacing:-.03em; font-weight:700; }}
  .lead {{ margin:0 0 24px; max-width:46ch; color:#333; }}
  .detail {{ margin:0 0 24px; padding:12px; background:#f4f4f4;
    border-left:3px solid var(--red); font:12px/1.5 ui-monospace,monospace;
    white-space:pre-wrap; word-break:break-word; color:#444; }}
  .actions {{ display:flex; flex-wrap:wrap; gap:12px; margin:0; }}
  .actions a {{ display:inline-block; padding:11px 18px; border:1px solid var(--ink);
    color:var(--ink); text-decoration:none; font-size:12px; letter-spacing:.08em;
    text-transform:uppercase; }}
  .actions a.primary {{ background:var(--ink); color:var(--paper); }}
  .actions a:hover {{ background:var(--red); border-color:var(--red); color:#fff; }}
</style>
</head>
<body>
<main>
  <p class="eyebrow">libgen <b>/</b> download</p>
  <h1>{html.escape(title)}</h1>
  <p class="lead">{html.escape(message)}</p>
  {detail_html}
  <p class="actions">
    <a class="primary" href="/?q={quote(md5)}">Искать это издание</a>
    <a href="/">Вернуться к поиску</a>
    {extra_links}
  </p>
</main>
</body>
</html>"""
        return self._send_bytes(
            body.encode("utf-8"),
            "text/html; charset=utf-8",
            status,
            cache="no-store",
        )

    # ------------------------------------------------------------------ output
    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> int:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._send_bytes(
            body,
            "application/json; charset=utf-8",
            status,
            cache="no-store",
            extra={"Access-Control-Allow-Origin": "*"},
        )

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = HTTPStatus.OK,
        *,
        cache: str = "no-store",
        extra: dict[str, str] | None = None,
    ) -> int:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)
        return int(status)

    def _send_local_file(self, path: Path, filename: str) -> int:
        """Serve a completed download with Range support."""
        try:
            handle = path.open("rb")
        except OSError:
            raise NotFound("The downloaded file is no longer on disk") from None
        try:
            handle.seek(0, 2)
            size = handle.tell()
            start = self._range_start()
            if start and start >= size:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                return int(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)

            status = HTTPStatus.PARTIAL_CONTENT if start else HTTPStatus.OK
            length = size - start
            ascii_name = filename.encode("ascii", "replace").decode("ascii")
            ascii_name = ascii_name.replace('"', "_")
            disposition = (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(filename)}"
            )
            content_type = (
                mimetypes.guess_type(filename)[0] or "application/octet-stream"
            )
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", disposition)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            if start:
                self.send_header(
                    "Content-Range", f"bytes {start}-{size - 1}/{size}"
                )
            self.end_headers()
            if self.command == "HEAD":
                return int(status)
            handle.seek(start)
            remaining = length
            while remaining > 0:
                block = handle.read(min(1024 * 1024, remaining))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            return 499
        finally:
            handle.close()
        return int(status)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _one(query: dict[str, list[str]], key: str) -> str | None:
        values = query.get(key)
        if not values:
            return None
        return values[0]

    @staticmethod
    def _flag(query: dict[str, list[str]], key: str) -> bool:
        value = (LibgenRequestHandler._one(query, key) or "").lower()
        return value in {"1", "true", "yes", "on"}

    @classmethod
    def _int(
        cls, query: dict[str, list[str]], key: str, default: int | None
    ) -> int | None:
        raw = cls._one(query, key)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except ValueError:
            raise InvalidInput(f"'{key}' must be an integer") from None

    def log_message(self, fmt: str, *args: Any) -> None:
        message = fmt % args
        print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    api: LibgenAPI | None = None,
    open_browser: bool = False,
) -> None:
    api = api or LibgenAPI()
    monitor = InfraMonitor(api.settings, api.cache, client=api.client)
    server = LibgenServer((host, port), api, infra=monitor)
    monitor.start()
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/"
    print(f"Libgen service is running at {url}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        server.shutdown()
        server.server_close()
        api.close()
