from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pytest

from libgen_service.api import LibgenAPI
from libgen_service.errors import DownloadError
from libgen_service.server import LibgenServer
from libgen_service.telegram import TelegramClient

from tests.conftest import DOWNLOAD_PAYLOAD


class StubInfra:
    def report(self, *, refresh: bool = False, dumps: bool = False):
        return {
            "generated_at": "2026-11-24T12:00:00+00:00",
            "cached": False,
            "mirrors": [],
            "warnings": [],
            "dumps": None,
        }

    def stop(self) -> None:
        pass


@pytest.fixture
def base_url(api: LibgenAPI):
    server = LibgenServer(("127.0.0.1", 0), api, infra=StubInfra())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.status, response.headers, json.loads(response.read().decode())


def post_json(url: str, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, response.headers, json.loads(response.read().decode())


def wait_job(url: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, _, data = get_json(url)
        if data["status"] in {"done", "error"}:
            return data
        time.sleep(0.02)
    raise AssertionError(f"Job did not finish in {timeout}s: {url}")


def test_health_endpoint(base_url: str):
    status, _, data = get_json(base_url + "/api/health")
    assert status == 200
    assert data["status"] == "ok"
    assert data["healthy"] == 1


def test_infra_endpoint(base_url: str):
    status, _, data = get_json(base_url + "/api/infra")
    assert status == 200
    assert data["mirrors"] == []
    assert data["stats"]["download_attempts"] == 0
    assert data["chain"]["steps"][0]["step"] == "search"
    assert "libgen.li" in data["chain"]["mirrors"][0]


def test_index_page_is_served(base_url: str):
    with urllib.request.urlopen(base_url + "/", timeout=10) as response:
        body = response.read().decode()
    assert response.status == 200
    assert "text/html" in response.headers["Content-Type"]
    assert "Libgen" in body
    assert "/api/search" in body
    assert "googleapis" not in body
    assert "doubleclick" not in body
    # The infrastructure dialog ships a topology map and transport mix.
    assert "renderTopology" in body
    assert "infra-map" in body
    assert "renderTransportMix" in body
    assert "renderMirrorDetail" in body
    assert "map-detail" in body
    # The book dialog can repost a file to a configured Telegram channel.
    assert "/api/telegram" in body
    assert "data-tg" in body
    assert "refreshTelegram" in body
    # Files can also be downloaded into the service with resume support.
    assert "/api/downloads" in body
    assert "data-save" in body
    assert "dlPollJob" in body


def test_search_endpoint(base_url: str):
    status, _, data = get_json(base_url + "/api/search?q=harry+potter&per_page=5")
    assert status == 200
    assert data["total"] == 2
    assert len(data["items"]) == 2
    assert data["items"][0]["title"]


def test_search_endpoint_requires_query(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(base_url + "/api/search", timeout=10)
    assert excinfo.value.code == 400
    payload = json.loads(excinfo.value.read().decode())
    assert "q" in payload["error"]


def test_book_endpoint(base_url: str):
    status, _, data = get_json(base_url + "/api/book/147748488")
    assert status == 200
    assert data["title"].startswith("Python Essentials 1")
    assert data["description"]
    assert data["files"][0]["download_url"].startswith("/api/download/")


def test_book_endpoint_404(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(base_url + "/api/book/999999999", timeout=10)
    assert excinfo.value.code == 404


def test_download_endpoint_streams_file(base_url: str, payload_md5: str):
    url = base_url + "/api/download/" + payload_md5
    with urllib.request.urlopen(url, timeout=10) as response:
        body = response.read()
        disposition = response.headers["Content-Disposition"]
    assert response.status == 200
    assert body == DOWNLOAD_PAYLOAD
    assert "attachment" in disposition
    assert "book.pdf" in disposition


def test_download_missing_file_returns_html_page(
    base_url: str, api: LibgenAPI, payload_md5: str
):
    api.client.missing_file = True
    url = base_url + "/api/download/" + payload_md5
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(url, timeout=10)
    assert excinfo.value.code == 404
    assert "text/html" in excinfo.value.headers["Content-Type"]
    body = excinfo.value.read().decode()
    assert "Файл недоступен" in body
    assert '"error"' not in body


def test_dead_file_page_links_isbn_from_list(
    base_url: str, api: LibgenAPI, payload_md5: str, monkeypatch
):
    api.client.missing_file = True
    monkeypatch.setattr(
        api,
        "file",
        lambda md5: {
            "editions": [
                {"title": "Python Essentials 1", "isbn": ["9798987762202"]}
            ]
        },
    )
    url = base_url + "/api/download/" + payload_md5
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(url, timeout=10)
    assert excinfo.value.code == 404
    body = excinfo.value.read().decode()
    assert "Файл недоступен" in body
    assert "identifier%3A9798987762202" in body


def test_availability_endpoint(base_url: str, payload_md5: str):
    status, _, data = get_json(base_url + "/api/availability/" + payload_md5)
    assert status == 200
    assert data["status"] == "ok"
    assert data["size"] == len(DOWNLOAD_PAYLOAD)


def test_download_rejects_bad_md5(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(base_url + "/api/download/not-an-md5", timeout=10)
    assert excinfo.value.code == 400


def test_cover_endpoint(base_url: str):
    with urllib.request.urlopen(
        base_url + "/api/cover/184c16eae281bf2ebea72eb6d7aa6f6d?libgen_id=4920181",
        timeout=10,
    ) as response:
        body = response.read()
    assert response.status == 200
    assert body.startswith(b"\xff\xd8\xff")


def test_cover_endpoint_404_when_missing(base_url: str, api: LibgenAPI, monkeypatch):
    from libgen_service.errors import NotFound

    def missing(*args, **kwargs):
        raise NotFound("no cover")

    monkeypatch.setattr(api, "cover", missing)
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(
            base_url + "/api/cover/184c16eae281bf2ebea72eb6d7aa6f6d?libgen_id=1",
            timeout=10,
        )
    assert excinfo.value.code == 404


def test_unknown_endpoint(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(base_url + "/nope", timeout=10)
    assert excinfo.value.code == 404


def test_favicon(base_url: str):
    with urllib.request.urlopen(base_url + "/favicon.ico", timeout=10) as response:
        assert response.status == 204


def test_telegram_status_reports_missing_config(base_url: str):
    status, _, data = get_json(base_url + "/api/telegram")
    assert status == 200
    assert data["configured"] is False
    assert data["max_bytes"] > 0


def test_telegram_repost_requires_configuration(base_url: str, payload_md5: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        post_json(base_url + "/api/telegram", {"md5": payload_md5})
    assert excinfo.value.code == 409
    payload = json.loads(excinfo.value.read().decode())
    assert payload["configured"] is False
    assert "LIBGEN_TELEGRAM_TOKEN" in payload["error"]


def test_telegram_repost_uploads_book(
    base_url: str, api: LibgenAPI, payload_md5: str, monkeypatch
):
    api.settings.telegram_token = "123:abc"
    api.settings.telegram_chat = "https://t.me/mychannel"
    captured: dict = {}

    monkeypatch.setattr(
        api,
        "file",
        lambda md5: {
            "md5": md5,
            "extension": "pdf",
            "size": len(DOWNLOAD_PAYLOAD),
            "editions": [
                {
                    "edition_id": "147748488",
                    "title": "Python Essentials 1",
                    "author": "Edube Interactive",
                    "year": "2023",
                    "isbn": ["9798987762202"],
                }
            ],
        },
    )

    def fake_download(md5: str, destination, *, progress=None, **kwargs):
        path = Path(destination) / "book.pdf"
        path.write_bytes(DOWNLOAD_PAYLOAD)
        if progress:
            progress(len(DOWNLOAD_PAYLOAD), len(DOWNLOAD_PAYLOAD))
        return {
            "path": str(path),
            "filename": path.name,
            "size": len(DOWNLOAD_PAYLOAD),
            "md5": md5,
            "verified": True,
        }

    def fake_send(self, path, *, caption, progress=None):
        captured["caption"] = caption
        captured["data"] = path.read_bytes()
        captured["chat"] = self.chat
        if progress:
            progress(len(captured["data"]), len(captured["data"]))
        return {
            "message_id": 7,
            "chat": "@mychannel",
            "message_url": "https://t.me/mychannel/7",
        }

    monkeypatch.setattr(api, "download_to", fake_download)
    monkeypatch.setattr(TelegramClient, "send_document", fake_send)

    status, _, data = post_json(
        base_url + "/api/telegram",
        {"md5": payload_md5, "edition_id": "147748488"},
    )
    assert status == 202
    job = wait_job(base_url + "/api/telegram/jobs/" + data["job"]["id"])
    assert job["status"] == "done"
    assert job["progress"] == 1.0
    result = job["result"]
    assert result["ok"] is True
    assert result["message_url"] == "https://t.me/mychannel/7"
    assert captured["data"] == DOWNLOAD_PAYLOAD
    assert captured["chat"] == "@mychannel"
    assert "Python Essentials 1" in captured["caption"]
    assert "Edube Interactive" in captured["caption"]
    assert "2023" in captured["caption"]
    # The card is compact: no ISBN or other file metadata.
    assert "9798987762202" not in captured["caption"]
    assert job["download"]["done"] == len(DOWNLOAD_PAYLOAD)
    assert job["upload"]["done"] == len(DOWNLOAD_PAYLOAD)


def test_telegram_repost_sends_cover_card(
    base_url: str, api: LibgenAPI, payload_md5: str, monkeypatch
):
    api.settings.telegram_token = "123:abc"
    api.settings.telegram_chat = "@mychannel"
    captured: dict = {}

    monkeypatch.setattr(
        api,
        "file",
        lambda md5: {
            "md5": md5,
            "extension": "pdf",
            "size": len(DOWNLOAD_PAYLOAD),
            "libgen_id": "4920181",
            "editions": [
                {
                    "edition_id": "147748488",
                    "title": "Python Essentials 1",
                    "author": "Edube Interactive",
                    "year": "2023",
                }
            ],
        },
    )
    monkeypatch.setattr(
        api, "cover", lambda md5, libgen_id=None: (b"\xff\xd8\xffcover", "image/jpeg")
    )

    def fake_download(md5: str, destination, *, progress=None, **kwargs):
        path = Path(destination) / "book.pdf"
        path.write_bytes(DOWNLOAD_PAYLOAD)
        if progress:
            progress(len(DOWNLOAD_PAYLOAD), len(DOWNLOAD_PAYLOAD))
        return {
            "path": str(path),
            "filename": path.name,
            "size": len(DOWNLOAD_PAYLOAD),
            "md5": md5,
            "verified": True,
        }

    def fake_photo(self, image, *, caption, filename="cover.jpg", progress=None, **kwargs):
        captured["photo"] = (image, caption, filename)
        if progress:
            progress(len(image), len(image))
        return {
            "message_id": 10,
            "chat": "@mychannel",
            "message_url": "https://t.me/mychannel/10",
        }

    def fake_send(self, path, *, caption, progress=None):
        captured["document_caption"] = caption
        if progress:
            progress(len(DOWNLOAD_PAYLOAD), len(DOWNLOAD_PAYLOAD))
        return {
            "message_id": 11,
            "chat": "@mychannel",
            "message_url": "https://t.me/mychannel/11",
        }

    monkeypatch.setattr(api, "download_to", fake_download)
    monkeypatch.setattr(TelegramClient, "send_photo", fake_photo)
    monkeypatch.setattr(TelegramClient, "send_document", fake_send)

    status, _, data = post_json(base_url + "/api/telegram", {"md5": payload_md5})
    assert status == 202
    job = wait_job(base_url + "/api/telegram/jobs/" + data["job"]["id"])
    assert job["status"] == "done"
    result = job["result"]
    assert result["message_url"] == "https://t.me/mychannel/11"
    assert result["card"]["message_url"] == "https://t.me/mychannel/10"
    image, caption, filename = captured["photo"]
    assert image == b"\xff\xd8\xffcover"
    assert filename == f"{payload_md5}.jpg"
    assert "Python Essentials 1" in caption
    # The card already carries the caption, so the file message stays clean.
    assert captured["document_caption"] == ""


def test_telegram_repost_rejects_oversized_file(
    base_url: str, api: LibgenAPI, payload_md5: str, monkeypatch
):
    api.settings.telegram_token = "123:abc"
    api.settings.telegram_chat = "@mychannel"
    api.settings.telegram_max_bytes = 10
    monkeypatch.setattr(
        api,
        "file",
        lambda md5: {
            "md5": md5,
            "extension": "pdf",
            "size": 1024,
            "editions": [{"title": "Too big"}],
        },
    )
    status, _, data = post_json(base_url + "/api/telegram", {"md5": payload_md5})
    assert status == 202
    job = wait_job(base_url + "/api/telegram/jobs/" + data["job"]["id"])
    assert job["status"] == "error"
    assert "too large" in job["error"].lower()


def test_telegram_repost_rejects_bad_json(base_url: str):
    request = urllib.request.Request(
        base_url + "/api/telegram",
        data=b"{not json",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=10)
    assert excinfo.value.code == 400
    payload = json.loads(excinfo.value.read().decode())
    assert "JSON" in payload["error"]


def test_telegram_job_unknown(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        get_json(base_url + "/api/telegram/jobs/does-not-exist")
    assert excinfo.value.code == 404


def test_download_endpoint_supports_range(base_url: str, payload_md5: str):
    request = urllib.request.Request(
        base_url + "/api/download/" + payload_md5,
        headers={"Range": "bytes=10-"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        body = response.read()
        assert response.status == 206
        assert response.headers["Accept-Ranges"] == "bytes"
        assert response.headers["Content-Range"] == (
            f"bytes 10-{len(DOWNLOAD_PAYLOAD) - 1}/{len(DOWNLOAD_PAYLOAD)}"
        )
        assert body == DOWNLOAD_PAYLOAD[10:]


def test_download_job_saves_and_serves_the_file(base_url: str, payload_md5: str):
    status, _, data = post_json(
        base_url + "/api/downloads",
        {"md5": payload_md5, "filename": "book.pdf"},
    )
    assert status == 202
    job_id = data["job"]["id"]
    job = wait_job(base_url + "/api/downloads/" + job_id)
    assert job["status"] == "done"
    assert job["progress"] == 1.0
    assert job["downloaded"] == len(DOWNLOAD_PAYLOAD)
    path = Path(job["path"])
    assert path.name == "book.pdf"
    assert path.read_bytes() == DOWNLOAD_PAYLOAD

    url = base_url + "/api/downloads/" + job_id + "/file"
    with urllib.request.urlopen(url, timeout=10) as response:
        assert response.status == 200
        assert "book.pdf" in response.headers["Content-Disposition"]
        assert response.read() == DOWNLOAD_PAYLOAD

    request = urllib.request.Request(url, headers={"Range": "bytes=5-"})
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 206
        assert response.read() == DOWNLOAD_PAYLOAD[5:]


def test_download_range_past_eof_is_416(
    base_url: str, payload_md5: str, api: LibgenAPI, monkeypatch
):
    from contextlib import contextmanager

    class EmptyStream:
        filename = "book.pdf"
        size = 10
        offset = 10
        content_type = "application/pdf"

        def chunks(self):
            return iter(())

    @contextmanager
    def fake_open(md5, *, offset=0):
        yield EmptyStream()

    monkeypatch.setattr(api, "open_download", fake_open)
    request = urllib.request.Request(
        base_url + "/api/download/" + payload_md5,
        headers={"Range": "bytes=10-"},
    )
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(request, timeout=10)
    assert excinfo.value.code == 416
    assert excinfo.value.headers["Content-Range"] == "bytes */10"


def test_download_job_unknown(base_url: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        get_json(base_url + "/api/downloads/does-not-exist")
    assert excinfo.value.code == 404


def test_download_job_sanitizes_filename(base_url: str, payload_md5: str, api: LibgenAPI):
    status, _, data = post_json(
        base_url + "/api/downloads",
        {"md5": payload_md5, "filename": "../../escape.pdf"},
    )
    assert status == 202
    job = wait_job(base_url + "/api/downloads/" + data["job"]["id"])
    assert job["status"] == "done"
    path = Path(job["path"]).resolve()
    assert path.parent == api.settings.download_dir.resolve()
    assert path.name == "escape.pdf"
    assert path.read_bytes() == DOWNLOAD_PAYLOAD


def _raw_head(base_url: str, path: str) -> bytes:
    parsed = urlparse(base_url)
    with socket.create_connection((parsed.hostname, parsed.port), timeout=5) as sock:
        request = (
            f"HEAD {path} HTTP/1.1\r\nHost: localhost\r\n"
            "Connection: close\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        chunks = []
        while True:
            block = sock.recv(65536)
            if not block:
                break
            chunks.append(block)
    return b"".join(chunks)


def test_head_download_query_is_rejected(base_url: str, payload_md5: str):
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(
            urllib.request.Request(
                base_url + "/api/download?md5=" + payload_md5, method="HEAD"
            ),
            timeout=10,
        )
    assert excinfo.value.code == 405


def test_head_download_job_file_sends_no_body(base_url: str, payload_md5: str):
    _, _, data = post_json(
        base_url + "/api/downloads", {"md5": payload_md5, "filename": "book.pdf"}
    )
    job = wait_job(base_url + "/api/downloads/" + data["job"]["id"])
    assert job["status"] == "done"
    response = _raw_head(base_url, f"/api/downloads/{job['id']}/file")
    head, _, body = response.partition(b"\r\n\r\n")
    assert b" 200 " in head.split(b"\r\n", 1)[0]
    assert body == b""


def test_download_job_reports_interruption(
    base_url: str, payload_md5: str, api: LibgenAPI, monkeypatch
):
    def boom(*args, **kwargs):
        raise DownloadError("connection lost; partial file kept at .book.part")

    monkeypatch.setattr(api, "download_to", boom)
    status, _, data = post_json(base_url + "/api/downloads", {"md5": payload_md5})
    assert status == 202
    job = wait_job(base_url + "/api/downloads/" + data["job"]["id"])
    assert job["status"] == "error"
    assert "partial file kept" in job["error"]
