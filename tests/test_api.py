from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from libgen_service.api import LibgenAPI, cover_bucket
from libgen_service.errors import (
    DownloadError,
    FileUnavailable,
    InvalidInput,
    NotFound,
)
from libgen_service.models import Book
from tests.conftest import DOWNLOAD_PAYLOAD, FakeClient

HARRY_MD5 = "184c16eae281bf2ebea72eb6d7aa6f6d"
PYTHON_MD5 = "abed2924cd3eedf0fac0c8d94a22620a"


def test_search_returns_books(api: LibgenAPI):
    result = api.search("harry potter")
    assert result.total == 2
    assert result.found == 2
    assert len(result.items) == 2
    titles = {book.title for book in result.items}
    assert "Harry Potter à l'école des sorciers 1" in titles
    harry = next(b for b in result.items if b.edition_id == "144156688")
    assert harry.language == "fre"
    assert harry.language_name == "French"
    assert harry.files[0].md5 == HARRY_MD5
    assert harry.files[0].ext == "epub"
    assert harry.files[0].size == 350208
    assert harry.to_dict()["cover_url"] == f"/api/cover/{HARRY_MD5}"


def test_search_filters_by_extension(api: LibgenAPI):
    only_pdf = api.search("harry potter", ext="pdf")
    assert only_pdf.items == []
    assert only_pdf.found == 0

    only_epub = api.search("harry potter", ext="epub")
    assert len(only_epub.items) == 2


def test_search_filters_by_language_and_year(api: LibgenAPI):
    assert len(api.search("harry potter", lang="fre").items) == 1
    assert len(api.search("harry potter", lang="eng").items) == 1
    assert len(api.search("harry potter", year_from=2020).items) == 1
    assert len(api.search("harry potter", year_to=2010).items) == 0


def test_search_pagination(api: LibgenAPI):
    first = api.search("harry potter", per_page=1, page=1)
    second = api.search("harry potter", per_page=1, page=2)
    assert first.pages == 2
    assert len(first.items) == 1 and len(second.items) == 1
    assert first.items[0].edition_id != second.items[0].edition_id


def test_search_sorting_by_title(api: LibgenAPI):
    result = api.search("harry potter", sort="title")
    titles = [book.title for book in result.items]
    assert titles == sorted(titles, key=str.casefold)


def test_search_sorts_across_all_batches(api: LibgenAPI, monkeypatch):
    ids = [str(index) for index in range(70)]

    def fake_search_ids(query, mode, topic):
        return ids, len(ids), False, []

    def fake_load_books(batch, mode):
        return [
            Book(
                edition_id=edition_id,
                title=f"Book {edition_id}",
                year=str(2000 + int(edition_id)),
            )
            for edition_id in batch
        ]

    monkeypatch.setattr(api, "_search_ids", fake_search_ids)
    monkeypatch.setattr(api, "_load_books", fake_load_books)
    result = api.search("anything", sort="year_desc", per_page=1)
    assert result.found == 70
    assert result.items[0].year == "2069"


def test_search_by_md5(api: LibgenAPI):
    result = api.search(PYTHON_MD5)
    assert result.mode == "md5"
    assert result.items
    assert result.items[0].title.startswith("Python Essentials 1")


def test_search_by_edonkey_uses_file_records(api: LibgenAPI):
    result = api.search("ed2k://|file|python.pdf|123|abc|/", mode="edonkey")
    assert result.mode == "edonkey"
    titles = {book.title for book in result.items}
    assert any(title.startswith("Python Essentials 1") for title in titles)
    assert any("Harry Potter" in title for title in titles)


def test_search_isbn_follows_edition_fallback(api: LibgenAPI):
    result = api.search("9785557654326", mode="isbn")
    assert result.mode == "isbn"
    assert result.total == 1
    assert len(result.items) == 1
    book = result.items[0]
    assert book.edition_id == "144156688"
    assert book.files[0].md5 == HARRY_MD5
    assert book.files[0].ext == "epub"


def test_search_validation(api: LibgenAPI):
    with pytest.raises(InvalidInput):
        api.search("   ")
    with pytest.raises(InvalidInput):
        api.search("abc", mode="md5")
    with pytest.raises(InvalidInput):
        api.search("x", topic="nope")
    with pytest.raises(InvalidInput):
        api.search("x", sort="nope")
    with pytest.raises(InvalidInput):
        api.search("x", page="abc")
    with pytest.raises(InvalidInput):
        api.search("x", year_from="abc")


def test_book_details(api: LibgenAPI):
    book = api.book("147748488")
    assert book.title.startswith("Python Essentials 1")
    assert book.author == "The OpenEDG Python Institute"
    assert book.language == "eng"
    assert "9798987762202" in book.isbn
    assert "Unleash Your Potential" in book.description
    assert "Welcome to Python Essentials 1" in book.toc
    assert book.files[0].ext == "epub"
    assert book.files[0].size == 3625273
    data = book.to_dict(detailed=True)
    assert data["description"]
    assert data["files"][0]["download_url"] == f"/api/download/{PYTHON_MD5}"


def test_author_falls_back_to_add_key_401(api: LibgenAPI):
    edition = {
        "title": "Normalized record",
        "author": "",
        "add": {
            "1": {"key": "401", "value": "Doe, John"},
            "2": {"key": "401", "value": "Roe, Jane"},
        },
        "files": {},
    }
    book = api._book_from("1", edition, {})
    assert book.author == "Doe, John, Roe, Jane"


def test_book_not_found(api: LibgenAPI):
    with pytest.raises(NotFound):
        api.book("999999999")
    with pytest.raises(InvalidInput):
        api.book("not-a-number")


def test_file_info_by_md5(api: LibgenAPI):
    info = api.file(PYTHON_MD5)
    assert info["md5"] == PYTHON_MD5
    assert info["extension"] == "epub"
    assert info["editions"][0]["title"].startswith("Python Essentials 1")
    with pytest.raises(InvalidInput):
        api.file("nope")


def test_resolve_skips_ad_page(api: LibgenAPI):
    info = api.resolve(HARRY_MD5)
    assert "ads.php" not in info["url"]
    assert "get.php?md5=" in info["url"]
    assert "key=TESTKEY123" in info["url"]
    # cached on the second call
    again = api.resolve(HARRY_MD5)
    assert again["url"] == info["url"]


def test_availability_probe_is_cached(
    api: LibgenAPI, fake_client: FakeClient
):
    data = api.check_availability(HARRY_MD5)
    assert data["status"] == "ok"
    assert data["size"] == len(DOWNLOAD_PAYLOAD)
    again = api.check_availability(HARRY_MD5)
    assert again["status"] == "ok"
    get_calls = [r for r in fake_client.requests if "get.php" in r[1]]
    assert len(get_calls) == 1


def test_availability_reports_missing_file(
    api: LibgenAPI, fake_client: FakeClient
):
    fake_client.missing_file = True
    data = api.check_availability(HARRY_MD5)
    assert data["status"] == "missing"


def test_download_verifies_md5(api: LibgenAPI, payload_md5: str, tmp_path: Path):
    target = tmp_path / "books"
    result = api.download_to(payload_md5, target)
    path = Path(result["path"])
    assert path.exists()
    assert path.read_bytes() == DOWNLOAD_PAYLOAD
    assert result["verified"] is True
    assert hashlib.md5(path.read_bytes()).hexdigest() == payload_md5
    stats = api.download_stats()
    assert stats["download_attempts"] == 1
    assert stats["downloads_ok"] == 1
    assert stats["dead_file_rate"] == 0.0


def test_download_rejects_corrupted_file(tmp_path: Path):
    client = FakeClient(corrupt=True)
    from libgen_service.cache import TTLCache
    from libgen_service.config import Settings

    settings = Settings(
        mirrors=("https://libgen.li",),
        cache_dir=tmp_path / "cache",
        min_interval=0.0,
    )
    api = LibgenAPI(
        settings,
        client=client,
        cache=TTLCache(tmp_path / "cache" / "cache.sqlite3", 600),
    )
    try:
        with pytest.raises(DownloadError):
            api.download_to("abed2924cd3eedf0fac0c8d94a22620a", tmp_path / "books")
        leftovers = list((tmp_path / "books").glob("*"))
        assert leftovers == []
    finally:
        api.close()


def test_dead_file_is_not_retried(api: LibgenAPI, fake_client: FakeClient):
    fake_client.missing_file = True
    with pytest.raises(FileUnavailable):
        with api.open_download(HARRY_MD5):
            pass
    ads_calls = [r for r in fake_client.requests if r[1].startswith("/ads.php")]
    get_calls = [r for r in fake_client.requests if "get.php" in r[1]]
    assert len(ads_calls) == 1
    assert len(get_calls) == 1
    stats = api.download_stats()
    assert stats["download_attempts"] == 1
    assert stats["dead_files"] == 1
    assert stats["dead_file_rate"] == 1.0


def test_missing_file_does_not_poison_mirror(tmp_path: Path):
    from libgen_service.config import Settings
    from libgen_service.http import HttpClient

    class Response:
        status_code = 500
        text = "<h1>Error</h1><p>File not found in DB</p>"
        headers = {"Content-Type": "text/html"}

        def close(self) -> None:
            pass

    class Session:
        def __init__(self) -> None:
            self.calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            return Response()

        def close(self) -> None:
            pass

    client = HttpClient(
        Settings(
            mirrors=("https://libgen.li",),
            cache_dir=tmp_path,
            min_interval=0.0,
        )
    )
    client.session = Session()
    try:
        with pytest.raises(FileUnavailable):
            client.get("/get.php?md5=" + "a" * 32)
        state = client.mirrors()[0]
        assert state["failures"] == 0
        assert state["healthy"] is True
    finally:
        client.close()


def test_cover_bucket_matches_real_paths():
    # Observed on libgen.li: /covers/5880000/... for id 5880701,
    # /covers/5545000/... for id 5545006.
    assert cover_bucket(5880701) == 5880000
    assert cover_bucket(5545006) == 5545000
    assert cover_bucket("5902123") == 5902000


def test_cover_is_cached(api: LibgenAPI):
    data, content_type = api.cover(HARRY_MD5, "4920181")
    assert data.startswith(b"\xff\xd8\xff")
    assert content_type == "image/jpeg"
    # second call must be served from disk
    again, _ = api.cover(HARRY_MD5, "4920181")
    assert again == data


def test_mirror_health_shape(api: LibgenAPI):
    health = api.health()
    assert health["status"] == "ok"
    assert health["mirrors"][0]["base"] == "https://libgen.li"


def test_download_resumes_partial_file(
    api: LibgenAPI, fake_client: FakeClient, payload_md5: str, tmp_path: Path
):
    target = tmp_path / "books"
    target.mkdir()
    part = target / f".{payload_md5}.part"
    part.write_bytes(DOWNLOAD_PAYLOAD[:500])

    result = api.download_to(payload_md5, target, resume=True, attempts=2)

    assert result["verified"] is True
    assert result["resumed"] is True
    assert Path(result["path"]).read_bytes() == DOWNLOAD_PAYLOAD
    assert not part.exists()
    assert fake_client.range_headers[-1] == "bytes=500-"


def test_download_finalizes_complete_part(
    api: LibgenAPI, payload_md5: str, tmp_path: Path
):
    target = tmp_path / "books"
    target.mkdir()
    part = target / f".{payload_md5}.part"
    part.write_bytes(DOWNLOAD_PAYLOAD)

    result = api.download_to(payload_md5, target, resume=True)

    assert result["verified"] is True
    assert result["resumed"] is True
    assert Path(result["path"]).read_bytes() == DOWNLOAD_PAYLOAD
    assert not part.exists()


def test_download_recovers_when_part_is_past_eof(
    api: LibgenAPI, payload_md5: str, tmp_path: Path
):
    target = tmp_path / "books"
    target.mkdir()
    part = target / f".{payload_md5}.part"
    part.write_bytes(DOWNLOAD_PAYLOAD + b"trailing garbage")

    result = api.download_to(payload_md5, target, resume=True, attempts=1)

    assert result["verified"] is True
    assert result["size"] == len(DOWNLOAD_PAYLOAD)
    assert Path(result["path"]).read_bytes() == DOWNLOAD_PAYLOAD
    assert not part.exists()


def test_download_ignores_part_from_a_different_file(
    api: LibgenAPI, payload_md5: str, tmp_path: Path
):
    target = tmp_path / "books"
    target.mkdir()
    # A previous version keyed the part by display name, so two books with the
    # same name could share (and corrupt) one partial payload.
    stale = target / ".book.pdf.part"
    stale.write_bytes(b"bytes from another book")

    result = api.download_to(
        payload_md5, target / "book.pdf", resume=True, attempts=1
    )

    assert result["verified"] is True
    assert Path(result["path"]).read_bytes() == DOWNLOAD_PAYLOAD
    assert stale.read_bytes() == b"bytes from another book"


def test_download_retries_after_dropped_connection(
    api: LibgenAPI,
    fake_client: FakeClient,
    payload_md5: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("libgen_service.api.time.sleep", lambda _seconds: None)
    fake_client.drops = 1
    retries: list[tuple[int, int]] = []

    result = api.download_to(
        payload_md5,
        tmp_path / "books",
        resume=True,
        attempts=2,
        on_retry=lambda attempt, message, delay: retries.append((attempt, delay)),
    )

    assert result["verified"] is True
    assert result["resumed"] is True
    assert Path(result["path"]).read_bytes() == DOWNLOAD_PAYLOAD
    assert retries == [(1, 1)]
    assert any(value.startswith("bytes=") for value in fake_client.range_headers)
