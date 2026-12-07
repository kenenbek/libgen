"""Post a downloaded book to a Telegram channel through the Bot API.

The bot token and the channel id live in the environment (see ``Settings``);
the browser only ever asks this process to publish a file.  Files are uploaded
to Telegram directly, so the channel receives the book itself, not a link to a
short-lived CDN URL.
"""

from __future__ import annotations

import html
import mimetypes
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable
from urllib.parse import urlparse

import requests

from .config import Settings
from .errors import InvalidInput, TelegramError, TelegramNotConfigured
from .models import human_size

CLOUD_API_HOST = "api.telegram.org"
CLOUD_DOCUMENT_LIMIT = 50 * 1024 * 1024
CAPTION_LIMIT = 1024

_USERNAME = r"[A-Za-z][A-Za-z0-9_]{4,31}"
_CHANNEL_LINK = re.compile(
    rf"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/({_USERNAME})(?:/\d+)?/?$",
    re.IGNORECASE,
)
_USERNAME_ONLY = re.compile(rf"^@?({_USERNAME})$")
_NUMERIC_CHAT = re.compile(r"^-?\d+$")


@dataclass
class TelegramJob:
    """Progress of one book publication, polled by the web UI."""

    id: str
    md5: str
    edition_id: str = ""
    status: str = "queued"
    stage: str = "queued"
    progress: float = 0.0
    download_done: int = 0
    download_total: int = 0
    upload_done: int = 0
    upload_total: int = 0
    result: dict[str, Any] | None = None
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
                "edition_id": self.edition_id,
                "status": self.status,
                "stage": self.stage,
                "progress": max(0.0, min(1.0, float(self.progress))),
                "download": {
                    "done": self.download_done,
                    "total": self.download_total,
                },
                "upload": {
                    "done": self.upload_done,
                    "total": self.upload_total,
                },
                "result": self.result,
                "error": self.error,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }

    @classmethod
    def create(cls, md5: str, edition_id: str = "") -> "TelegramJob":
        return cls(id=uuid.uuid4().hex, md5=md5, edition_id=edition_id)


class _StreamingBody:
    """Iterable with a known length so requests does not use chunked encoding."""

    def __init__(self, iterator: Iterable[bytes], length: int) -> None:
        self._iterator = iterator
        self._length = length

    def __iter__(self):
        return iter(self._iterator)

    def __len__(self) -> int:
        return self._length


def _multipart_body(
    fields: dict[str, str],
    upload: tuple[str, str, BinaryIO | bytes, str, int],
    *,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[Iterable[bytes], str, int]:
    """Stream a multipart/form-data body without buffering the whole file.

    ``requests`` builds a ``files=`` payload in memory, which is painful for a
    256 MB book.  A custom iterable with ``__len__`` keeps the request
    streaming, sends an exact Content-Length and reports real upload progress.
    """

    boundary = f"----libgen{uuid.uuid4().hex}"
    name, filename, data, content_type, size = upload
    safe_name = filename.replace('"', "_")
    preamble = bytearray()
    for field_name, value in fields.items():
        preamble += (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode("utf-8")
    file_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{name}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"--{boundary}--\r\n".encode("ascii")
    total = len(preamble) + len(file_header) + int(size) + 2 + len(tail)

    def chunks() -> Iterable[bytes]:
        yield bytes(preamble)
        yield file_header
        done = 0
        if isinstance(data, (bytes, bytearray)):
            block = 64 * 1024
            for start in range(0, len(data), block):
                chunk = bytes(data[start : start + block])
                done += len(chunk)
                yield chunk
                if progress is not None:
                    progress(done, size)
        else:
            while True:
                chunk = data.read(1024 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                yield chunk
                if progress is not None:
                    progress(done, size)
        if progress is not None and done < size:
            progress(size, size)
        yield b"\r\n"
        yield tail

    content_type_header = f"multipart/form-data; boundary={boundary}"
    return _StreamingBody(chunks(), total), content_type_header, total


def normalize_chat(value: str) -> str:
    """Turn a channel link or @username into a Bot API ``chat_id``."""
    raw = (value or "").strip()
    if not raw:
        raise InvalidInput(
            "Set LIBGEN_TELEGRAM_CHAT to the channel @username, numeric id or link"
        )
    if _NUMERIC_CHAT.match(raw):
        return raw
    if "t.me/+" in raw or "joinchat" in raw:
        raise InvalidInput(
            "Private invite links cannot be used by bots: pass the numeric "
            "channel id (for example -1001234567890) instead"
        )
    match = _CHANNEL_LINK.match(raw)
    if match:
        return "@" + match.group(1)
    match = _USERNAME_ONLY.match(raw)
    if match:
        return "@" + match.group(1)
    raise InvalidInput(
        "Unsupported channel reference: use @username, a numeric id "
        "(-100...) or a https://t.me/username link"
    )


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _clip(value: str, limit: int) -> str:
    value = _clean(value)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _escape_clip(value: str, limit: int) -> str:
    """HTML-escape ``value`` while keeping the escaped text within ``limit``.

    Escaping can expand a character to five bytes (``&`` -> ``&amp;``), so
    clipping the raw title first is not enough for Telegram's caption limit.
    """
    value = _clean(value)
    out: list[str] = []
    used = 0
    for char in value:
        piece = html.escape(char)
        if used + len(piece) + 1 > limit:
            return "".join(out).rstrip() + "…"
        out.append(piece)
        used += len(piece)
    return "".join(out)


def build_caption(
    info: dict[str, Any],
    *,
    limit: int = CAPTION_LIMIT,
) -> str:
    """Build the compact card caption: title, author and year.

    Telegram shows this under the cover photo; the book file follows as a
    separate message.  Everything else (ISBN, pages, size) is omitted on
    purpose: the card should stay readable in a channel.
    """
    edition = (info.get("editions") or [{}])[0] if info else {}
    title = _clip(edition.get("title") or "Без названия", 300)
    author = _clip(edition.get("author") or "", 200)
    year = _clip(edition.get("year") or "", 20)

    lines = [f"<b>{html.escape(title)}</b>"]
    byline = " · ".join(part for part in (author, year) if part)
    if byline:
        lines.append(html.escape(byline))
    caption = "\n".join(lines)
    if len(caption) > limit:
        # Keep the title, trim the byline and re-clip the escaped title so
        # entities such as ``&amp;`` cannot push it past the caption limit.
        caption = f"<b>{_escape_clip(title, max(1, limit - 7))}</b>"
    return caption


class TelegramClient:
    """Small wrapper around the Bot API calls the service needs."""

    def __init__(
        self,
        settings: Settings,
        *,
        session: requests.Session | None = None,
    ) -> None:
        self.settings = settings
        self._session = session or requests.Session()
        if session is None and settings.proxy:
            self._session.proxies.update(
                {"http": settings.proxy, "https": settings.proxy}
            )

    def close(self) -> None:
        self._session.close()

    @property
    def configured(self) -> bool:
        return bool(self.settings.telegram_token and self.settings.telegram_chat)

    @property
    def api_base(self) -> str:
        return (self.settings.telegram_api_base or "https://api.telegram.org").rstrip(
            "/"
        )

    @property
    def is_cloud(self) -> bool:
        return urlparse(self.api_base).hostname == CLOUD_API_HOST

    @property
    def limit_bytes(self) -> int:
        limit = max(0, int(self.settings.telegram_max_bytes))
        if self.is_cloud:
            return min(limit, CLOUD_DOCUMENT_LIMIT)
        return limit

    @property
    def chat(self) -> str:
        return normalize_chat(self.settings.telegram_chat)

    def status(self) -> dict[str, Any]:
        configured = self.configured
        payload: dict[str, Any] = {
            "configured": configured,
            "chat": "",
            "api_base": self.api_base,
            "cloud": self.is_cloud,
            "max_bytes": max(0, int(self.settings.telegram_max_bytes)),
            "limit_bytes": self.limit_bytes,
        }
        if configured:
            try:
                payload["chat"] = self.chat
            except InvalidInput as exc:
                payload["configured"] = False
                payload["error"] = str(exc)
        return payload

    def check_size(self, size: int) -> None:
        size = int(size or 0)
        if size <= 0:
            return
        limit = self.limit_bytes
        if size <= limit:
            return
        if self.is_cloud and size <= max(0, int(self.settings.telegram_max_bytes)):
            raise TelegramError(
                "Telegram Cloud Bot API accepts documents up to 50 MB. "
                "Run a local Bot API server and set LIBGEN_TELEGRAM_API_BASE "
                "to publish larger books (up to LIBGEN_TELEGRAM_MAX_MB)."
            )
        raise TelegramError(
            f"File is too large for Telegram: {human_size(size)} > "
            f"{human_size(limit)} (LIBGEN_TELEGRAM_MAX_MB)"
        )

    def message_url(self, message_id: Any) -> str | None:
        try:
            number = int(message_id)
        except (TypeError, ValueError):
            return None
        chat = self.chat
        if chat.startswith("@"):
            return f"https://t.me/{chat[1:]}/{number}"
        return None

    def _require_configured(self) -> None:
        if not self.configured:
            raise TelegramNotConfigured(
                "Telegram is not configured: set LIBGEN_TELEGRAM_TOKEN and "
                "LIBGEN_TELEGRAM_CHAT"
            )

    def _call(
        self,
        method: str,
        *,
        fields: dict[str, str],
        upload: tuple[str, str, BinaryIO | bytes, str, int],
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        self._require_configured()
        token = self.settings.telegram_token.strip()
        url = f"{self.api_base}/bot{token}/{method}"
        body, content_type, length = _multipart_body(
            fields, upload, progress=progress
        )
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(length),
        }
        try:
            response = self._session.post(
                url,
                data=body,
                headers=headers,
                timeout=(10, 600),
            )
        except requests.RequestException as exc:
            message = str(exc)
            if token:
                message = message.replace(token, "<token>")
            raise TelegramError(f"Telegram request failed: {message}") from None

        try:
            payload = response.json()
        except ValueError:
            raise TelegramError(
                f"Telegram returned HTTP {response.status_code}"
            ) from None
        if not response.ok or not isinstance(payload, dict) or not payload.get("ok"):
            description = (
                payload.get("description")
                if isinstance(payload, dict)
                else None
            )
            raise TelegramError(
                description or f"Telegram returned HTTP {response.status_code}"
            )
        return payload.get("result") or {}

    def _message(self, result: dict[str, Any]) -> dict[str, Any]:
        message_id = result.get("message_id")
        chat = result.get("chat") or {}
        username = chat.get("username")
        return {
            "message_id": message_id,
            "chat": f"@{username}" if username else self.chat,
            "message_url": self.message_url(message_id),
        }

    def send_photo(
        self,
        image: bytes,
        *,
        caption: str,
        filename: str = "cover.jpg",
        content_type: str = "image/jpeg",
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """Publish the cover card (photo + compact caption)."""
        self._require_configured()
        result = self._call(
            "sendPhoto",
            fields={
                "chat_id": self.chat,
                "caption": caption,
                "parse_mode": "HTML",
            },
            upload=("photo", filename, image, content_type, len(image)),
            progress=progress,
        )
        return self._message(result)

    def send_document(
        self,
        path: Path,
        *,
        caption: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, Any]:
        """Publish the book file itself, optionally with a caption."""
        self._require_configured()
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        with path.open("rb") as handle:
            result = self._call(
                "sendDocument",
                fields={
                    "chat_id": self.chat,
                    "caption": caption,
                    "parse_mode": "HTML",
                },
                upload=("document", path.name, handle, mime, size),
                progress=progress,
            )
        return self._message(result)
