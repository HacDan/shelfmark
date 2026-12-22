"""Tests for /api/releases with direct_download provider context."""

from __future__ import annotations

import importlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from shelfmark.release_sources import (
    ColumnAlign,
    ColumnRenderType,
    ColumnSchema,
    Release,
    ReleaseColumnConfig,
    SourceUnavailableError,
)


@pytest.fixture(scope="module")
def main_module():
    """Import `shelfmark.main` with background startup disabled."""
    with patch("shelfmark.download.orchestrator.start"):
        import shelfmark.main as main

        importlib.reload(main)
        return main


@pytest.fixture
def client(main_module):
    return main_module.app.test_client()


class _FakeDirectSource:
    last_search_type = "title_author"

    def get_record(self, record_id, *, fetch_download_count=True):
        assert record_id == "md5-abc"
        assert fetch_download_count is True
        return SimpleNamespace(
            id="md5-abc",
            title="The Gun Seller",
            author="Iain Banks",
            preview="https://example.com/cover.jpg",
            description=None,
            publisher=None,
            year=None,
            language=None,
            source="direct_download",
            source_url=None,
        )

    def search(self, book, plan, expand_search=False, content_type="ebook"):
        assert book.provider == "direct_download"
        assert book.provider_id == "md5-abc"
        assert book.title == "The Gun Seller"
        assert plan.primary_query
        return [
            Release(
                source="direct_download",
                source_id="md5-rel-1",
                title="The Gun Seller",
                format="epub",
                size="2 MB",
            )
        ]

    def get_column_config(self):
        return ReleaseColumnConfig(
            columns=[
                ColumnSchema(
                    key="format",
                    label="Format",
                    render_type=ColumnRenderType.BADGE,
                    align=ColumnAlign.CENTER,
                    width="80px",
                ),
            ],
            grid_template="minmax(0,2fr) 80px",
        )


def test_releases_accepts_direct_download_provider(main_module, client):
    fake_direct_source = _FakeDirectSource()

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch(
            "shelfmark.release_sources.get_source", return_value=fake_direct_source
        ) as mock_get_source:
            with patch(
                "shelfmark.release_sources.list_available_sources",
                side_effect=AssertionError("list_available_sources should not be called"),
            ):
                resp = client.get(
                    "/api/releases",
                    query_string={
                        "provider": "direct_download",
                        "book_id": "md5-abc",
                    },
                )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["sources_searched"] == ["direct_download"]
    assert body["book"]["provider"] == "direct_download"
    assert body["book"]["provider_id"] == "md5-abc"
    assert body["book"]["title"] == "The Gun Seller"
    assert body["releases"][0]["source"] == "direct_download"
    assert body["releases"][0]["source_id"] == "md5-rel-1"
    assert body["search_info"]["direct_download"]["search_type"] == "title_author"
    assert mock_get_source.call_count == 2
    assert all(call.args == ("direct_download",) for call in mock_get_source.call_args_list)


def test_releases_falls_back_to_the_session_users_default_languages(main_module, client):
    """A request without a language filter searches in the reader's own languages."""
    import shelfmark.core.search_plan as search_plan

    planned_languages: list[list[str] | None] = []

    class _LanguageProbeSource(_FakeDirectSource):
        def search(self, book, plan, expand_search=False, content_type="ebook"):
            planned_languages.append(plan.languages)
            return []

    def fake_get(key, default=None, user_id=None):
        if key == "BOOK_LANGUAGE":
            return ["de"] if user_id == 42 else ["en"]
        return default

    with client.session_transaction() as session:
        session["user_id"] = "reader"
        session["db_user_id"] = 42

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch.object(search_plan, "config", SimpleNamespace(get=fake_get)):
            with patch("shelfmark.release_sources.get_source", return_value=_LanguageProbeSource()):
                resp = client.get(
                    "/api/releases",
                    query_string={
                        "provider": "direct_download",
                        "book_id": "md5-abc",
                    },
                )

    assert resp.status_code == 200
    assert planned_languages == [["de"]]


def test_releases_direct_provider_returns_404_when_book_missing(main_module, client):
    class _MissingDirectSource:
        def get_record(self, record_id, *, fetch_download_count=True):
            assert record_id == "missing-md5"
            assert fetch_download_count is True
            return None

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch(
            "shelfmark.release_sources.get_source", return_value=_MissingDirectSource()
        ) as mock_get_source:
            resp = client.get(
                "/api/releases",
                query_string={
                    "provider": "direct_download",
                    "book_id": "missing-md5",
                },
            )

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "Book not found in release source"}
    mock_get_source.assert_called_once_with("direct_download")


def test_releases_accepts_direct_source_query_mode(main_module, client):
    class _QueryDirectSource:
        last_search_type = "manual"

        def search(self, book, plan, expand_search=False, content_type="ebook"):
            assert book.provider == "manual"
            assert book.title == "Pride and Prejudice"
            assert plan.source_filters is not None
            assert plan.manual_query == "Pride and Prejudice"
            assert plan.source_filters.author == ["Jane Austen"]
            assert plan.source_filters.format == ["epub"]
            assert content_type == "ebook"
            return [
                Release(
                    source="direct_download",
                    source_id="md5-rel-query",
                    title="Pride and Prejudice",
                    format="epub",
                    size="1 MB",
                    extra={
                        "author": "Jane Austen",
                        "preview": "https://example.com/cover.jpg",
                    },
                )
            ]

        def get_column_config(self):
            return ReleaseColumnConfig(
                columns=[
                    ColumnSchema(
                        key="format",
                        label="Format",
                        render_type=ColumnRenderType.BADGE,
                        align=ColumnAlign.CENTER,
                        width="80px",
                    ),
                ],
                grid_template="minmax(0,2fr) 80px",
            )

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch(
            "shelfmark.release_sources.get_source", return_value=_QueryDirectSource()
        ) as mock_get_source:
            resp = client.get(
                "/api/releases",
                query_string={
                    "source": "direct_download",
                    "query": "Pride and Prejudice",
                    "author": "Jane Austen",
                    "format": "epub",
                },
            )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["sources_searched"] == ["direct_download"]
    assert body["book"]["provider"] == "manual"
    assert body["book"]["title"] == "Pride and Prejudice"
    assert body["releases"][0]["source"] == "direct_download"
    assert body["releases"][0]["source_id"] == "md5-rel-query"
    mock_get_source.assert_called_once_with("direct_download")


def test_releases_direct_query_attaches_release_ownership_and_library_status(main_module, client):
    class _LibraryQueryDirectSource:
        last_search_type = "manual"

        def search(self, book, plan, expand_search=False, content_type="ebook"):
            return [
                Release(
                    source="direct_download",
                    source_id="md5-rel-owned",
                    title="Pride and Prejudice",
                    format="epub",
                    size="1 MB",
                    extra={"author": "Jane Austen"},
                ),
                Release(
                    source="direct_download",
                    source_id="md5-rel-missing",
                    title="Emma",
                    format="epub",
                    size="1 MB",
                    extra={"author": "Jane Austen"},
                ),
                Release(
                    source="direct_download",
                    source_id="md5-rel-unknown",
                    title="Anonymous Work",
                    format="epub",
                    size="1 MB",
                ),
            ]

        def get_column_config(self):
            return ReleaseColumnConfig(
                columns=[
                    ColumnSchema(
                        key="format",
                        label="Format",
                        render_type=ColumnRenderType.BADGE,
                        align=ColumnAlign.CENTER,
                        width="80px",
                    ),
                ],
                grid_template="minmax(0,2fr) 80px",
            )

    status = [
        {
            "name": "calibre",
            "display_name": "Calibre",
            "content_types": ["ebook"],
            "state": "ready",
            "item_count": 12,
            "age_seconds": 2.0,
            "message": None,
        }
    ]
    seen: list[tuple[str, str, tuple[str, ...]]] = []

    def fake_ownership(book):
        seen.append((book.provider, book.title, tuple(book.authors or [])))
        if book.provider == "manual":
            return {"ebook": "owned"}
        if book.title == "Pride and Prejudice":
            return {"ebook": "owned"}
        if book.title == "Emma":
            return {"ebook": None}
        raise AssertionError(f"unexpected ownership check for {book.title!r}")

    with (
        patch.object(main_module, "get_auth_mode", return_value="none"),
        patch("shelfmark.release_sources.get_source", return_value=_LibraryQueryDirectSource()),
        patch("shelfmark.core.library_index.ownership", side_effect=fake_ownership),
        patch("shelfmark.core.library_index.status", return_value=status),
    ):
        resp = client.get(
            "/api/releases",
            query_string={
                "source": "direct_download",
                "query": "Pride and Prejudice",
                "author": "Jane Austen",
                "format": "epub",
            },
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["library_status"] == status
    assert body["book"]["library"] == {"ebook": "owned"}

    releases = body["releases"]
    assert releases[0]["library"] == {"ebook": "owned"}
    assert releases[1]["library"] == {"ebook": None}
    assert "library" not in releases[2]
    assert sorted((provider, title) for provider, title, _ in seen) == [
        ("direct_download", "Emma"),
        ("direct_download", "Pride and Prejudice"),
        ("manual", "Pride and Prejudice"),
    ]
    assert all(
        provider != "direct_download" or authors == ("Jane Austen",)
        for provider, _, authors in seen
    )


def test_releases_direct_query_keeps_noisy_titles_unlabelled_for_missing(main_module, client):
    class _NoisyDirectSource:
        last_search_type = "manual"

        def search(self, book, plan, expand_search=False, content_type="ebook"):
            titles = [
                "Pride and Prejudice (Illustrated)",
                "Emma (Illustrated Edition)",
                "Persuasion: A Novel",
                "Northanger Abbey",
            ]
            return [
                Release(
                    source="direct_download",
                    source_id=f"md5-rel-{index}",
                    title=title,
                    format="epub",
                    size="1 MB",
                    extra={"author": "Jane Austen"},
                )
                for index, title in enumerate(titles)
            ]

        def get_column_config(self):
            return ReleaseColumnConfig(
                columns=[
                    ColumnSchema(
                        key="format",
                        label="Format",
                        render_type=ColumnRenderType.BADGE,
                        align=ColumnAlign.CENTER,
                        width="80px",
                    ),
                ],
                grid_template="minmax(0,2fr) 80px",
            )

    def fake_ownership(book):
        if book.provider == "manual":
            return {"ebook": None}
        assert book.authors == ["Jane Austen"]
        if book.title == "Pride and Prejudice":
            return {"ebook": "owned"}
        return {"ebook": None}

    with (
        patch.object(main_module, "get_auth_mode", return_value="none"),
        patch("shelfmark.release_sources.get_source", return_value=_NoisyDirectSource()),
        patch("shelfmark.core.library_index.ownership", side_effect=fake_ownership),
    ):
        resp = client.get(
            "/api/releases",
            query_string={
                "source": "direct_download",
                "query": "Pride and Prejudice",
                "author": "Jane Austen",
                "format": "epub",
            },
        )

    assert resp.status_code == 200
    releases = resp.get_json()["releases"]
    # A parenthetical note can be stripped to find an owned copy, but never to claim a miss.
    assert releases[0]["library"] == {"ebook": "owned"}
    assert "library" not in releases[1]
    # Subtitle punctuation stays unlabelled unless an owned match is found.
    assert "library" not in releases[2]
    # A clear title still gets the verified miss.
    assert releases[3]["library"] == {"ebook": None}


def test_release_source_record_endpoint_returns_generic_browse_record(main_module, client):
    fake_direct_source = _FakeDirectSource()

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch(
            "shelfmark.release_sources.get_source", return_value=fake_direct_source
        ) as mock_get_source:
            resp = client.get("/api/release-sources/direct_download/records/md5-abc")

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["id"] == "md5-abc"
    assert body["title"] == "The Gun Seller"
    assert body["source"] == "direct_download"
    mock_get_source.assert_called_once_with("direct_download")


def test_releases_direct_provider_returns_503_when_source_unavailable(main_module, client):
    class _UnavailableDirectSource:
        def get_record(self, record_id, *, fetch_download_count=True):
            raise SourceUnavailableError(
                "Unable to reach download source. Network restricted or mirrors are blocked."
            )

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch("shelfmark.release_sources.get_source", return_value=_UnavailableDirectSource()):
            resp = client.get(
                "/api/releases",
                query_string={
                    "provider": "direct_download",
                    "book_id": "md5-abc",
                },
            )

    assert resp.status_code == 503
    assert resp.get_json() == {
        "error": "Unable to reach download source. Network restricted or mirrors are blocked."
    }


def test_release_source_record_endpoint_returns_503_when_source_unavailable(main_module, client):
    class _UnavailableDirectSource:
        def get_record(self, record_id, *, fetch_download_count=True):
            raise SourceUnavailableError(
                "Unable to reach download source. Network restricted or mirrors are blocked."
            )

    with patch.object(main_module, "get_auth_mode", return_value="none"):
        with patch("shelfmark.release_sources.get_source", return_value=_UnavailableDirectSource()):
            resp = client.get("/api/release-sources/direct_download/records/md5-abc")

    assert resp.status_code == 503
    assert resp.get_json() == {
        "error": "Unable to reach download source. Network restricted or mirrors are blocked."
    }
