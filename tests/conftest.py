from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from libgen_service.api import LibgenAPI
from libgen_service.cache import TTLCache
from libgen_service.config import Settings
from libgen_service.errors import FileUnavailable

FIXTURES = Path(__file__).parent / "fixtures"
DOWNLOAD_PAYLOAD = (b"%PDF-1.4\n" + b"fake book content\n" * 200) + b"%%EOF\n"


class FakeResponse:
    def __init__(
        self,
        *,
        text: str = "",
        content: bytes = b"",
        url: str = "https://libgen.li/",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        fail_after: int | None = None,
    ) -> None:
        self.text = text
        self.content = content
        self.url = url
        self.status_code = status_code
        self.headers = headers or {}
        self.fail_after = fail_after
        self.mirror_base = "https://libgen.li"
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        sent = 0
        for start in range(0, len(self.content), chunk_size):
            chunk = self.content[start : start + chunk_size]
            if self.fail_after is not None and sent + len(chunk) > self.fail_after:
                remaining = self.fail_after - sent
                if remaining > 0:
                    yield chunk[:remaining]
                raise ConnectionResetError("simulated dropped connection")
            yield chunk
            sent += len(chunk)

    def close(self) -> None:
        self.closed = True


class FakeClient:
    """Drop-in replacement for HttpClient backed by real captured fixtures."""

    def __init__(
        self,
        *,
        payload: bytes = DOWNLOAD_PAYLOAD,
        corrupt: bool = False,
        missing_file: bool = False,
    ) -> None:
        self.payload = payload
        self.corrupt = corrupt
        self.missing_file = missing_file
        self.requests: list[tuple[str, str, dict]] = []
        self.range_headers: list[str] = []
        self.drops = 0

    def _json(self, name: str) -> dict:
        return json.loads((FIXTURES / name).read_text(encoding="utf-8-sig"))

    def get(self, path: str, **kwargs):
        params = kwargs.get("params") or {}
        self.requests.append(("GET", path, params))
        if path == "/json.php":
            ids = [i for i in str(params.get("ids", "")).split(",") if i]
            if params.get("object") == "e":
                source = "edition_full.json" if params.get("addkeys") == "*" else "editions_small.json"
            elif params.get("object") == "f":
                source = "files_small.json"
            else:
                source = "editions_small.json"
            data = self._json(source)
            filtered = {key: value for key, value in data.items() if key in ids}
            return FakeResponse(text=json.dumps(filtered), url="https://libgen.li/json.php")
        if "objects%5B%5D=e" in path and "curtab=e" in path:
            return FakeResponse(
                text=(FIXTURES / "editions_like.html").read_text(encoding="utf-8-sig"),
                url="https://libgen.li" + path,
            )
        if path.startswith("/file.php?md5="):
            md5 = path.split("md5=", 1)[-1]
            fid = {
                "184c16eae281bf2ebea72eb6d7aa6f6d": "100406413",
                "abed2924cd3eedf0fac0c8d94a22620a": "104838884",
            }.get(md5)
            html = (
                f'<a href="json.php?object=f&addkeys=*&ids={fid}">JSON</a>'
                if fid
                else "<html><body>File not found</body></html>"
            )
            return FakeResponse(text=html, url=f"https://libgen.li/file.php?md5={md5}")
        if path.startswith("/ads.php"):
            md5 = path.split("md5=", 1)[-1]
            html = (
                "<html><body>"
                f'<a href="get.php?md5={md5}&key=TESTKEY123">download</a>'
                '<a href="https://ads.example/tracker">ad</a>'
                "</body></html>"
            )
            return FakeResponse(text=html, url=f"https://libgen.li/ads.php?md5={md5}")
        if "get.php" in path:
            if self.missing_file:
                return FakeResponse(
                    text="<h1>Error</h1><p>File not found in DB</p>",
                    url=path,
                    status_code=500,
                    headers={"Content-Type": "text/html; charset=UTF-8"},
                )
            payload = b"corrupted bytes" if self.corrupt else self.payload
            headers = kwargs.get("headers") or {}
            range_header = str(headers.get("Range") or "")
            start = 0
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header)
            if match:
                start = int(match.group(1))
                self.range_headers.append(range_header)
            if start >= len(payload) and start:
                return FakeResponse(
                    url=path,
                    status_code=416,
                    headers={"Content-Range": f"bytes */{len(payload)}"},
                )
            body = payload[start:]
            fail_after = None
            if self.drops > 0:
                self.drops -= 1
                fail_after = max(1, len(payload) // 3)
            if start:
                return FakeResponse(
                    content=body,
                    url=path,
                    status_code=206,
                    headers={
                        "Content-Type": "application/pdf",
                        "Content-Length": str(len(body)),
                        "Content-Range": (
                            f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                        ),
                        "Content-Disposition": 'attachment; filename="book.pdf"',
                    },
                    fail_after=fail_after,
                )
            return FakeResponse(
                content=body,
                url=path,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(len(body)),
                    "Content-Disposition": 'attachment; filename="book.pdf"',
                },
                fail_after=fail_after,
            )
        if path.startswith("/covers/"):
            return FakeResponse(
                content=b"\xff\xd8\xff\xe0fake-jpeg",
                url="https://libgen.li" + path,
                headers={"Content-Type": "image/jpeg"},
            )
        if path.startswith("/index.php"):
            return FakeResponse(
                text=(FIXTURES / "search.html").read_text(encoding="utf-8-sig"),
                url="https://libgen.li/index.php",
            )
        raise AssertionError(f"Unexpected GET {path}")

    def post(self, path: str, data: dict, **kwargs):
        self.requests.append(("POST", path, data))
        if path == "/batchsearchindex.php":
            if data.get("objects") == "f" and data.get("searchin") == "md5":
                html = (
                    "<table><tr><td>md5</td><td>x</td><td>1</td>"
                    "<td>104838884</td></tr></table>"
                )
            elif data.get("objects") == "f" and data.get("searchin") == "edonkey":
                html = (
                    "<table><tr><td>ed2k</td><td>x</td><td>2</td>"
                    "<td>100406413, 104838884</td></tr></table>"
                )
            elif data.get("searchin") == "isbn":
                html = (FIXTURES / "batch_isbn_like.html").read_text(
                    encoding="utf-8-sig"
                )
            else:
                html = (FIXTURES / "batch_small.html").read_text(encoding="utf-8-sig")
            return FakeResponse(text=html, url="https://libgen.li/batchsearchindex.php")
        raise AssertionError(f"Unexpected POST {path}")

    def request(self, method: str, path: str, **kwargs):
        if method.upper() == "GET":
            response = self.get(path, **kwargs)
            if self.missing_file and "get.php" in path:
                response.close()
                raise FileUnavailable(
                    "The file is missing from Libgen storage "
                    "(File not found in DB)"
                )
            return response
        raise AssertionError(f"Unexpected {method} {path}")

    def mirrors(self):
        return [
            {
                "base": "https://libgen.li",
                "healthy": True,
                "failures": 0,
                "blocked_for": 0.0,
                "last_error": None,
                "last_ok": None,
            }
        ]

    def probe_all(self, timeout: float = 8.0):
        return []

    def close(self) -> None:
        pass


@pytest.fixture
def fake_client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def api(tmp_path: Path, fake_client: FakeClient) -> LibgenAPI:
    settings = Settings(
        mirrors=("https://libgen.li",),
        cache_dir=tmp_path / "cache",
        cache_ttl=600,
        download_dir=tmp_path / "downloads",
        min_interval=0.0,
    )
    cache = TTLCache(tmp_path / "cache" / "cache.sqlite3", 600)
    instance = LibgenAPI(settings, client=fake_client, cache=cache)
    yield instance
    instance.close()


@pytest.fixture
def payload_md5() -> str:
    return hashlib.md5(DOWNLOAD_PAYLOAD).hexdigest()
