from __future__ import annotations

from pathlib import Path

import pytest
import requests

from libgen_service.config import Settings
from libgen_service.errors import InvalidInput, TelegramError, TelegramNotConfigured
from libgen_service.telegram import TelegramClient, TelegramJob, build_caption, normalize_chat


class FakeTelegramResponse:
    def __init__(self, payload, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

    def json(self):
        return self._payload


class FakeTelegramSession:
    def __init__(self, response):
        self.response = response
        self.calls: list[dict] = []

    def post(self, url, *, data, headers, timeout):
        body = b"".join(data)
        self.calls.append(
            {
                "url": url,
                "headers": headers,
                "body": body,
                "timeout": timeout,
            }
        )
        return self.response

    def close(self):
        pass


@pytest.mark.parametrize(
    "value,expected",
    [
        ("@mychannel", "@mychannel"),
        ("mychannel", "@mychannel"),
        ("https://t.me/mychannel", "@mychannel"),
        ("https://t.me/mychannel/12", "@mychannel"),
        ("http://www.telegram.me/mychannel/", "@mychannel"),
        ("-1001234567890", "-1001234567890"),
    ],
)
def test_normalize_chat(value: str, expected: str):
    assert normalize_chat(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "https://t.me/+abcdef", "https://t.me/joinchat/abc", "not a channel!"],
)
def test_normalize_chat_rejects_unsupported(value: str):
    with pytest.raises(InvalidInput):
        normalize_chat(value)


def test_caption_contains_only_title_author_year():
    info = {
        "extension": "pdf",
        "size": 2 * 1024 * 1024,
        "md5": "a" * 32,
        "editions": [
            {
                "title": "Clean Code",
                "author": "Robert C. Martin",
                "publisher": "Prentice Hall",
                "year": "2008",
                "language_name": "English",
                "pages": 464,
                "isbn": ["9780132350884"],
                "description": "A handbook of agile software craftsmanship. " * 200,
            }
        ],
    }
    caption = build_caption(info)
    assert caption == "<b>Clean Code</b>\nRobert C. Martin · 2008"
    assert len(caption) <= 1024
    # The card is intentionally compact: no ISBN, pages, size or description.
    assert "9780132350884" not in caption
    assert "464" not in caption
    assert "PDF" not in caption


def test_caption_handles_missing_metadata():
    assert build_caption({}) == "<b>Без названия</b>"


def test_caption_clips_a_very_long_title():
    caption = build_caption({"editions": [{"title": "x" * 5000}]})
    assert len(caption) <= 1024
    assert caption.startswith("<b>")
    assert caption.endswith("…</b>")


def test_caption_counts_html_escaped_characters():
    caption = build_caption({"editions": [{"title": "&" * 5000}]})
    assert len(caption) <= 1024
    assert caption.endswith("…</b>")


def test_cloud_limit_is_capped_at_50_mb(tmp_path: Path):
    settings = Settings(
        mirrors=("https://libgen.li",),
        cache_dir=tmp_path,
        telegram_token="123:abc",
        telegram_chat="@mychannel",
        telegram_max_bytes=256 * 1024 * 1024,
    )
    client = TelegramClient(settings)
    try:
        assert client.is_cloud is True
        assert client.limit_bytes == 50 * 1024 * 1024
        client.check_size(10 * 1024 * 1024)
        with pytest.raises(TelegramError) as excinfo:
            client.check_size(60 * 1024 * 1024)
        assert "50 MB" in str(excinfo.value)
    finally:
        client.close()


def test_local_api_allows_larger_files(tmp_path: Path):
    settings = Settings(
        mirrors=("https://libgen.li",),
        cache_dir=tmp_path,
        telegram_token="123:abc",
        telegram_chat="@mychannel",
        telegram_api_base="http://127.0.0.1:8081",
        telegram_max_bytes=256 * 1024 * 1024,
    )
    client = TelegramClient(settings)
    try:
        assert client.is_cloud is False
        assert client.limit_bytes == 256 * 1024 * 1024
        client.check_size(200 * 1024 * 1024)
    finally:
        client.close()


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "mirrors": ("https://libgen.li",),
        "cache_dir": tmp_path,
        "telegram_token": "123:abc",
        "telegram_chat": "https://t.me/mychannel",
    }
    values.update(overrides)
    return Settings(**values)


def test_send_photo_posts_cover_card(tmp_path: Path):
    response = FakeTelegramResponse(
        {
            "ok": True,
            "result": {
                "message_id": 41,
                "chat": {"username": "mychannel"},
            },
        }
    )
    session = FakeTelegramSession(response)
    client = TelegramClient(_settings(tmp_path), session=session)
    image = b"\xff\xd8\xffcover"
    seen: list[tuple[int, int]] = []
    result = client.send_photo(
        image,
        caption="<b>Book</b>",
        filename="cover.jpg",
        progress=lambda done, total: seen.append((done, total)),
    )
    assert seen[-1] == (len(image), len(image))
    assert result == {
        "message_id": 41,
        "chat": "@mychannel",
        "message_url": "https://t.me/mychannel/41",
    }
    call = session.calls[0]
    assert call["url"] == "https://api.telegram.org/bot123:abc/sendPhoto"
    body = call["body"]
    assert b'name="photo"' in body
    assert b'filename="cover.jpg"' in body
    assert b"@mychannel" in body
    assert b"<b>Book</b>" in body
    assert b"\xff\xd8\xffcover" in body
    assert int(call["headers"]["Content-Length"]) == len(body)
    assert "Transfer-Encoding" not in call["headers"]


def test_send_document_posts_file_and_caption(tmp_path: Path):
    book = tmp_path / "book.pdf"
    book.write_bytes(b"%PDF-1.4 fake")
    response = FakeTelegramResponse(
        {
            "ok": True,
            "result": {
                "message_id": 42,
                "chat": {"username": "mychannel"},
            },
        }
    )
    session = FakeTelegramSession(response)
    client = TelegramClient(_settings(tmp_path), session=session)
    seen: list[tuple[int, int]] = []
    result = client.send_document(
        book,
        caption="<b>Book</b>",
        progress=lambda done, total: seen.append((done, total)),
    )
    assert seen[-1] == (len(b"%PDF-1.4 fake"), len(b"%PDF-1.4 fake"))
    assert result == {
        "message_id": 42,
        "chat": "@mychannel",
        "message_url": "https://t.me/mychannel/42",
    }
    call = session.calls[0]
    assert call["url"] == "https://api.telegram.org/bot123:abc/sendDocument"
    body = call["body"]
    assert b'name="document"' in body
    assert b'filename="book.pdf"' in body
    assert b"@mychannel" in body
    assert b"<b>Book</b>" in body
    assert b"%PDF-1.4 fake" in body
    assert int(call["headers"]["Content-Length"]) == len(body)
    assert "Transfer-Encoding" not in call["headers"]


def test_send_document_surfaces_api_error(tmp_path: Path):
    book = tmp_path / "book.pdf"
    book.write_bytes(b"data")
    response = FakeTelegramResponse(
        {"ok": False, "description": "Bad Request: chat not found"}, status_code=400
    )
    client = TelegramClient(
        _settings(tmp_path), session=FakeTelegramSession(response)
    )
    with pytest.raises(TelegramError) as excinfo:
        client.send_document(book, caption="caption")
    assert "chat not found" in str(excinfo.value)


def test_send_document_requires_configuration(tmp_path: Path):
    client = TelegramClient(
        _settings(tmp_path, telegram_token="", telegram_chat=""),
        session=FakeTelegramSession(FakeTelegramResponse({"ok": True})),
    )
    with pytest.raises(TelegramNotConfigured):
        client.send_document(tmp_path / "book.pdf", caption="caption")


class ExplodingSession:
    def post(self, *args, **kwargs):
        raise requests.ConnectionError(
            "connection failed for https://api.telegram.org/bot123:abc/sendDocument"
        )

    def close(self):
        pass


def test_send_document_hides_token_in_errors(tmp_path: Path):
    book = tmp_path / "book.pdf"
    book.write_bytes(b"data")
    client = TelegramClient(_settings(tmp_path), session=ExplodingSession())
    with pytest.raises(TelegramError) as excinfo:
        client.send_document(book, caption="caption")
    assert "123:abc" not in str(excinfo.value)
    assert "<token>" in str(excinfo.value)


def test_job_snapshot_tracks_progress_and_errors():
    job = TelegramJob.create("a" * 32, "147748488")
    job.update(
        status="running",
        stage="downloading",
        progress=0.42,
        download_done=420,
        download_total=1000,
    )
    snapshot = job.snapshot()
    assert snapshot["id"] == job.id
    assert snapshot["status"] == "running"
    assert snapshot["stage"] == "downloading"
    assert snapshot["progress"] == 0.42
    assert snapshot["download"] == {"done": 420, "total": 1000}
    job.fail("boom")
    snapshot = job.snapshot()
    assert snapshot["status"] == "error"
    assert snapshot["error"] == "boom"
