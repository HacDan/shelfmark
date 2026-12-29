"""Tests for the direct Z-Library app-API provider."""

from __future__ import annotations

import json
from io import BytesIO
from threading import Event
from types import SimpleNamespace

import pytest
import requests

from shelfmark.core import mirrors
from shelfmark.core.models import SearchFilters
from shelfmark.core.zlib_session import parse_zlib_session
from shelfmark.release_sources import BrowseRecord
from shelfmark.release_sources.direct_download import (
    DirectDownloadSource,
    mirror_pool,
    registry,
    zlibrary,
)
from shelfmark.release_sources.direct_download.common import MIN_VALID_FILE_SIZE

SESSION = "remix_userid=12345; remix_userkey=secret-key"
BASE = "https://zlib.test"
BOOK_ID = "128370132"
BOOK_HASH = "1cc817"
RECORD_ID = f"zlib:{BOOK_ID}:{BOOK_HASH}"
LINK = "https://cdn.example/book.epub?sig=abc"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: object = None,
        text: str | None = None,
    ) -> None:
        self.status_code = status_code
        if text is not None:
            self.text = text
        elif payload is None:
            self.text = ""
        else:
            self.text = json.dumps(payload)


class FakeSession:
    def __init__(
        self,
        get_responses: list[object] | None = None,
        post_responses: list[object] | None = None,
    ) -> None:
        self.get_responses = list(get_responses or [])
        self.post_responses = list(post_responses or [])
        self.get_calls: list[tuple[str, dict[str, object]]] = []
        self.post_calls: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> object:
        self.get_calls.append((url, kwargs))
        response = self.get_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, url: str, **kwargs: object) -> object:
        self.post_calls.append((url, kwargs))
        response = self.post_responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture(autouse=True)
def _clear_mirror_state(monkeypatch):
    monkeypatch.setattr(mirror_pool, "_last_good_mirror", {})


def _configure(monkeypatch, **overrides):
    values: dict[str, object] = {
        "DIRECT_DOWNLOAD_ENABLED": True,
        "ZLIB_SESSION": SESSION,
        "ZLIB_MIRROR_URLS": [BASE],
        "SOURCE_PRIORITY": [{"id": "zlib", "enabled": True}],
    }
    values.update(overrides)

    def fake_get(key: str, default=None, user_id=None):
        del user_id
        return values.get(key, default)

    monkeypatch.setattr(zlibrary.config, "get", fake_get)
    monkeypatch.setattr(mirrors, "_get_config", lambda: SimpleNamespace(get=fake_get))
    return values


def _wire(monkeypatch, session: FakeSession) -> None:
    monkeypatch.setattr(zlibrary.network, "get_public_session", lambda: session)


def _plan(
    manual_query=None,
    *,
    languages=None,
    isbn_candidates=(),
    author="",
    titles=(),
    filters=None,
):
    variants = [SimpleNamespace(title=title, languages=None) for title in titles]
    return SimpleNamespace(
        manual_query=manual_query,
        source_filters=filters,
        languages=languages,
        isbn_candidates=list(isbn_candidates),
        author=author,
        title_variants=variants,
        grouped_title_variants=variants,
        primary_query=None,
    )


def _search_payload(books, *, total=0):
    return {"success": 1, "pagination": {"total_items": total}, "books": books}


def _browse_record() -> BrowseRecord:
    return BrowseRecord(
        id=RECORD_ID,
        title="The Hobbit",
        source="direct_download",
        format="epub",
        size="2.2 MB",
        source_url=f"{BASE}/book/public-id/the-hobbit.html",
    )


def test_parse_session_accepts_cookie_values_and_rejects_partial_values():
    full = "remix_userid=12345; remix_userkey=secret-key"
    assert parse_zlib_session(f"Cookie: foo=bar; {full}") == ("12345", "secret-key")
    assert parse_zlib_session(full) == ("12345", "secret-key")
    assert parse_zlib_session('remix_userid="12345"; remix_userkey="secret-key"') == (
        "12345",
        "secret-key",
    )
    assert parse_zlib_session("remix_userid=12345") is None
    assert parse_zlib_session("remix_userkey=secret-key") is None
    assert parse_zlib_session("") is None


def test_provider_enabled_requires_mirror_session_and_toggle(monkeypatch):
    values = _configure(monkeypatch)
    provider = zlibrary.ZLibraryProvider()

    assert provider.is_enabled()

    values["ZLIB_SESSION"] = ""
    assert not provider.is_enabled()

    values["ZLIB_SESSION"] = SESSION
    values["ZLIB_MIRROR_URLS"] = []
    assert not provider.is_enabled()

    values["ZLIB_MIRROR_URLS"] = [BASE]
    values["SOURCE_PRIORITY"] = [{"id": "zlib", "enabled": False}]
    assert not provider.is_enabled()

    values["SOURCE_PRIORITY"] = [{"id": "welib", "enabled": True}]
    assert not provider.is_enabled()

    values["SOURCE_PRIORITY"] = None
    assert provider.is_enabled()


def test_search_posts_eapi_query_and_parses_filtered_books(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        post_responses=[
            FakeResponse(
                payload={
                    "success": 1,
                    "pagination": {"total_items": 4},
                    "books": [
                        {
                            "id": 123,
                            "hash": "abc123",
                            "title": "The Hobbit &amp; There",
                            "author": "J.R.R. Tolkien",
                            "publisher": "Allen &amp; Unwin",
                            "year": 1937,
                            "language": "English",
                            "extension": "EPUB",
                            "filesizeString": "2.2 MB",
                            "href": f"{BASE}/book/public-id/the-hobbit.html",
                            "cover": "https://cdn.example/cover.jpg",
                            "description": "A classic.",
                        },
                        {
                            "id": 124,
                            "hash": "def456",
                            "title": "French Book",
                            "language": "French",
                            "extension": "epub",
                        },
                        {
                            "id": 125,
                            "hash": "ghi789",
                            "title": "PDF Book",
                            "language": "English",
                            "extension": "pdf",
                        },
                        {
                            "id": 126,
                            "hash": "",
                            "title": "Missing Hash",
                            "language": "English",
                            "extension": "epub",
                        },
                    ],
                }
            )
        ]
    )
    _wire(monkeypatch, session)
    plan = _plan(
        "The Hobbit",
        languages=["en"],
        filters=SearchFilters(format=["epub"], lang=["en"]),
    )
    provider = zlibrary.ZLibraryProvider()

    records = provider.search(SimpleNamespace(title="The Hobbit"), plan)

    assert len(session.post_calls) == 1
    url, kwargs = session.post_calls[0]
    assert url == f"{BASE}/eapi/book/search"
    assert kwargs["allow_redirects"] is False
    assert kwargs["cookies"] == {"remix_userid": "12345", "remix_userkey": "secret-key"}
    headers = kwargs["headers"]
    assert isinstance(headers, dict)
    assert headers["source"] == "shelfmark"
    assert headers["remix-userid"] == "12345"
    assert headers["remix-userkey"] == "secret-key"
    assert headers["Content-Type"].startswith("application/x-www-form-urlencoded")
    fields = kwargs["data"]
    assert isinstance(fields, list)
    assert ("message", "The Hobbit") in fields
    assert ("page", "1") in fields
    assert ("limit", "50") in fields
    assert ("order", "relevance") in fields
    assert ("languages[]", "english") in fields
    assert ("extensions[]", "epub") in fields

    assert len(records) == 1
    record = records[0]
    assert record.id == "zlib:123:abc123"
    assert record.title == "The Hobbit & There"
    assert record.author == "J.R.R. Tolkien"
    assert record.publisher == "Allen & Unwin"
    assert record.year == "1937"
    assert record.language == "en"
    assert record.format == "epub"
    assert record.size == "2.2 MB"
    assert record.preview == "https://cdn.example/cover.jpg"
    assert record.description == "A classic."
    assert record.source_url == f"{BASE}/book/public-id/the-hobbit.html"
    assert provider.last_search_type == "manual"
    assert provider.total_results == 4


def test_search_tries_isbn_then_title_and_author(monkeypatch):
    _configure(monkeypatch)
    empty = FakeResponse(payload=_search_payload([], total=0))
    found = FakeResponse(
        payload=_search_payload(
            [
                {
                    "id": 123,
                    "hash": "abc123",
                    "title": "The Hobbit",
                    "author": "J.R.R. Tolkien",
                    "language": "English",
                    "extension": "epub",
                    "href": "/book/x/the-hobbit.html",
                }
            ],
            total=1,
        )
    )
    session = FakeSession(post_responses=[empty, found])
    _wire(monkeypatch, session)
    plan = _plan(
        isbn_candidates=["9780261102217"],
        author="J.R.R. Tolkien",
        titles=["The Hobbit"],
    )
    provider = zlibrary.ZLibraryProvider()

    records = provider.search(SimpleNamespace(title="The Hobbit"), plan)

    messages = []
    for _url, kwargs in session.post_calls:
        fields = kwargs["data"]
        assert isinstance(fields, list)
        messages.append(dict(fields)["message"])
    assert messages == ["9780261102217", "The Hobbit J.R.R. Tolkien"]
    assert provider.last_search_type == "title_author"
    assert provider.total_results == 1
    assert len(records) == 1
    assert records[0].source_url == f"{BASE}/book/x/the-hobbit.html"


def test_search_fails_over_to_next_mirror(monkeypatch):
    _configure(monkeypatch, ZLIB_MIRROR_URLS=["https://bad.test", "https://good.test"])
    good = FakeResponse(
        payload=_search_payload(
            [
                {
                    "id": 123,
                    "hash": "abc123",
                    "title": "The Hobbit",
                    "language": "English",
                    "extension": "epub",
                    "href": "/book/x/the-hobbit.html",
                }
            ],
            total=1,
        )
    )
    session = FakeSession(post_responses=[requests.exceptions.ConnectionError("boom"), good])
    _wire(monkeypatch, session)
    provider = zlibrary.ZLibraryProvider()

    records = provider.search(
        SimpleNamespace(title="The Hobbit"),
        _plan("The Hobbit", filters=SearchFilters(format=["epub"], lang=[])),
    )

    assert [url for url, _kwargs in session.post_calls] == [
        "https://bad.test/eapi/book/search",
        "https://good.test/eapi/book/search",
    ]
    assert len(records) == 1
    assert records[0].source_url == "https://good.test/book/x/the-hobbit.html"
    assert mirror_pool._last_good_mirror["zlib"] == "https://good.test"


def test_search_reports_every_failed_mirror(monkeypatch):
    _configure(monkeypatch, ZLIB_MIRROR_URLS=["https://one.test", "https://two.test"])
    session = FakeSession(
        post_responses=[
            FakeResponse(
                status_code=503,
                text="<html><title>Checking your browser</title></html>",
            ),
            FakeResponse(status_code=429, text=""),
        ]
    )
    _wire(monkeypatch, session)
    provider = zlibrary.ZLibraryProvider()

    with pytest.raises(zlibrary.DirectDownloadUnavailableError) as exc_info:
        provider.search(
            SimpleNamespace(title="The Hobbit"),
            _plan("The Hobbit", filters=SearchFilters(format=["epub"], lang=[])),
        )

    message = str(exc_info.value)
    assert "Unable to search Z-Library on any configured mirror" in message
    assert "https://one.test" in message
    assert "web page instead of JSON" in message
    assert "https://two.test" in message
    assert "HTTP 429" in message
    assert mirror_pool._last_good_mirror == {}


def test_search_reports_rejected_session(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        post_responses=[
            FakeResponse(status_code=400, payload={"success": 0, "error": "Access denied"})
        ]
    )
    _wire(monkeypatch, session)
    provider = zlibrary.ZLibraryProvider()

    with pytest.raises(zlibrary.DirectDownloadUnavailableError) as exc_info:
        provider.search(
            SimpleNamespace(title="The Hobbit"),
            _plan("The Hobbit", filters=SearchFilters(format=["epub"], lang=[])),
        )

    message = str(exc_info.value)
    assert "rejected the session" in message
    assert "ZLIB_SESSION" in message


def test_search_rate_limit_message_is_clear(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(post_responses=[FakeResponse(status_code=429, text="")])
    _wire(monkeypatch, session)

    with pytest.raises(
        zlibrary.DirectDownloadUnavailableError,
        match="limiting search requests right now",
    ):
        zlibrary.ZLibraryProvider().search(
            SimpleNamespace(title="The Hobbit"),
            _plan("The Hobbit", filters=SearchFilters(format=["epub"], lang=[])),
        )


def test_get_record_uses_detail_endpoint(monkeypatch):
    _configure(monkeypatch)
    detail = {
        "success": 1,
        "book": {
            "id": int(BOOK_ID),
            "title": "Claude AI Bible &amp; More",
            "author": "Stephen Clear",
            "year": 2026,
            "publisher": "Independent",
            "language": "English",
            "extension": "epub",
            "filesizeString": "398 KB",
            "cover": "https://cdn.example/cover.jpg",
            "href": f"{BASE}/book/public-id/claude.html",
            "description": "A guide.",
            "deleted": 0,
        },
    }
    session = FakeSession(get_responses=[FakeResponse(payload=detail)])
    _wire(monkeypatch, session)
    provider = zlibrary.ZLibraryProvider()

    record = provider.get_record(RECORD_ID)

    assert record is not None
    assert record.id == RECORD_ID
    assert record.title == "Claude AI Bible & More"
    assert record.author == "Stephen Clear"
    assert record.publisher == "Independent"
    assert record.year == "2026"
    assert record.language == "en"
    assert record.format == "epub"
    assert record.size == "398 KB"
    assert record.preview == "https://cdn.example/cover.jpg"
    assert record.description == "A guide."
    assert record.source_url == f"{BASE}/book/public-id/claude.html"
    url, kwargs = session.get_calls[0]
    assert url == f"{BASE}/eapi/book/{BOOK_ID}/{BOOK_HASH}"
    assert kwargs["cookies"] == {"remix_userid": "12345", "remix_userkey": "secret-key"}
    assert kwargs["allow_redirects"] is False
    assert provider.get_record("bad-id") is None


def test_download_resolves_signed_link_and_writes_file(monkeypatch, tmp_path):
    _configure(monkeypatch)
    session = FakeSession(
        get_responses=[
            FakeResponse(
                payload={
                    "success": 1,
                    "file": {
                        "downloadLink": LINK,
                        "allowDownload": True,
                        "extension": "epub",
                    },
                }
            )
        ]
    )
    _wire(monkeypatch, session)
    file_bytes = b"x" * (MIN_VALID_FILE_SIZE + 100)
    downloads: list[tuple[str, str, dict[str, object]]] = []

    def fake_download(
        link, size, progress_callback, cancel_flag, selector, status_callback, **kwargs
    ):
        del progress_callback, cancel_flag, selector, status_callback
        downloads.append((link, size, kwargs))
        return BytesIO(file_bytes)

    monkeypatch.setattr(zlibrary.downloader, "download_url", fake_download)
    destination = tmp_path / "book.epub"

    result = zlibrary.ZLibraryProvider().download(
        _browse_record(), destination, None, Event(), None
    )

    assert result == LINK
    assert destination.read_bytes() == file_bytes
    url, kwargs = session.get_calls[0]
    assert url == f"{BASE}/eapi/book/{BOOK_ID}/{BOOK_HASH}/file"
    assert kwargs["cookies"] == {"remix_userid": "12345", "remix_userkey": "secret-key"}
    headers = kwargs["headers"]
    assert isinstance(headers, dict)
    assert headers["remix-userid"] == "12345"
    assert headers["remix-userkey"] == "secret-key"
    assert kwargs["allow_redirects"] is False
    assert downloads[0][0] == LINK
    assert downloads[0][1] == "2.2 MB"
    assert downloads[0][2]["use_cf_cookies"] is False
    assert downloads[0][2]["referer"] == f"{BASE}/"


def test_download_rejects_disallowed_file(monkeypatch, tmp_path):
    _configure(monkeypatch)
    session = FakeSession(
        get_responses=[
            FakeResponse(
                payload={
                    "success": 1,
                    "file": {"downloadLink": LINK, "allowDownload": False},
                }
            )
        ]
    )
    _wire(monkeypatch, session)

    with pytest.raises(
        zlibrary.DirectDownloadUnavailableError,
        match="did not allow the download",
    ):
        zlibrary.ZLibraryProvider().download(
            _browse_record(), tmp_path / "book.epub", None, Event(), None
        )


@pytest.mark.parametrize("status_code", [200, 400])
def test_download_reports_limit_reached(monkeypatch, tmp_path, status_code):
    _configure(monkeypatch)
    session = FakeSession(
        get_responses=[
            FakeResponse(
                status_code=status_code,
                payload={"success": 0, "error": "Daily download limit reached"},
            )
        ]
    )
    _wire(monkeypatch, session)

    with pytest.raises(
        zlibrary.DirectDownloadUnavailableError,
        match="download limit reached",
    ):
        zlibrary.ZLibraryProvider().download(
            _browse_record(), tmp_path / "book.epub", None, Event(), None
        )


def test_download_reports_rejected_session(monkeypatch, tmp_path):
    _configure(monkeypatch)
    session = FakeSession(
        get_responses=[
            FakeResponse(status_code=400, payload={"success": 0, "error": "Please login"})
        ]
    )
    _wire(monkeypatch, session)

    with pytest.raises(
        zlibrary.DirectDownloadUnavailableError,
        match="rejected the session",
    ):
        zlibrary.ZLibraryProvider().download(
            _browse_record(), tmp_path / "book.epub", None, Event(), None
        )


def test_download_rejects_html_payload(monkeypatch, tmp_path):
    _configure(monkeypatch)
    session = FakeSession(
        get_responses=[
            FakeResponse(
                payload={
                    "success": 1,
                    "file": {"downloadLink": LINK, "allowDownload": True},
                }
            )
        ]
    )
    _wire(monkeypatch, session)
    monkeypatch.setattr(
        zlibrary.downloader,
        "download_url",
        lambda *_args, **_kwargs: BytesIO(b"<!doctype html>" + b"x" * 12000),
    )
    destination = tmp_path / "book.epub"

    result = zlibrary.ZLibraryProvider().download(
        _browse_record(), destination, None, Event(), None
    )

    assert result is None
    assert not destination.exists()


def test_cancelled_download_does_not_call_api(monkeypatch, tmp_path):
    _configure(monkeypatch)
    session = FakeSession()
    _wire(monkeypatch, session)
    cancel = Event()
    cancel.set()

    result = zlibrary.ZLibraryProvider().download(
        _browse_record(), tmp_path / "book.epub", None, cancel, None
    )

    assert result is None
    assert session.get_calls == []


def test_registry_exposes_provider_and_routes_zlib_records(monkeypatch):
    assert [provider.id for provider in registry.create_providers()] == [
        "welib",
        "zlib",
        "oceanofpdf",
    ]
    _configure(monkeypatch)
    record = SimpleNamespace(id=RECORD_ID, source_url="", source="direct_download")
    provider = registry.provider_for_record(record)

    assert provider is not None
    assert provider.id == "zlib"
    assert provider.handles(f"{BASE}/book/x/y.html")
    assert not provider.handles("https://other.example/book/x")


def test_direct_download_source_returns_zlib_results(monkeypatch):
    _configure(monkeypatch)
    session = FakeSession(
        post_responses=[
            FakeResponse(
                payload=_search_payload(
                    [
                        {
                            "id": 123,
                            "hash": "abc123",
                            "title": "The Hobbit",
                            "author": "J.R.R. Tolkien",
                            "language": "English",
                            "extension": "epub",
                            "filesizeString": "2.2 MB",
                            "href": f"{BASE}/book/x/the-hobbit.html",
                        }
                    ],
                    total=1,
                )
            )
        ]
    )
    _wire(monkeypatch, session)
    source = DirectDownloadSource()
    plan = _plan(
        "The Hobbit",
        filters=SearchFilters(format=["epub"], lang=[]),
    )

    releases = source.search(SimpleNamespace(title="The Hobbit"), plan)

    assert len(releases) == 1
    release = releases[0]
    assert release.source == "direct_download"
    assert release.source_id == "zlib:123:abc123"
    assert release.extra["direct_download_provider"] == "zlib"
    assert release.download_url == f"{BASE}/book/x/the-hobbit.html"
    assert source.last_search_type == "manual"
    assert source.total_results == 1
