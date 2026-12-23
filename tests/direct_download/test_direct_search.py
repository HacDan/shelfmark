"""Direct Download search works without Anna's Archive."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shelfmark.core.config import config
from shelfmark.core.models import SearchFilters
from shelfmark.release_sources import BrowseRecord
from shelfmark.release_sources.direct_download import (
    DirectDownloadSource,
    mirror_pool,
    registry,
    welib,
)

WANTED = "06f35f78072e0eeb802a2c3d82807006"

SEARCH_HTML = f"""
<div class="book-list">
  <div class="book-card">
    <a href="/md5/{WANTED}"><h2>The Hobbit</h2></a>
    <a href="/search?q=Tolkien%2C%20J.R.R.">Tolkien, J.R.R.</a>
    <div class="mb-1 overflow-x-auto">
      <span class="uppercase">EPUB</span>
      <span>· English</span>
      <span>· 2009</span>
      <span>· 2.2 MB</span>
    </div>
    <img src="/cover.jpg" alt="cover">
  </div>
</div>
"""


@pytest.fixture(autouse=True)
def _clear_mirror_state(monkeypatch):
    monkeypatch.setattr(mirror_pool, "_last_good_mirror", {})


def _values(**overrides):
    values = {
        "DIRECT_DOWNLOAD_ENABLED": True,
        "WELIB_SESSION": "session-value",
        "WELIB_MIRROR_URLS": ["https://welib.test"],
        "SOURCE_PRIORITY": [{"id": "welib", "enabled": True}],
    }
    values.update(overrides)
    return values


def _plan() -> SimpleNamespace:
    return SimpleNamespace(
        manual_query="The Hobbit",
        source_filters=SearchFilters(format=["epub"], lang=["en"]),
        languages=["en"],
        isbn_candidates=[],
        author="",
        title_variants=[],
        grouped_title_variants=[],
    )


def _source(monkeypatch, values):
    def fake_get(key, default=None, user_id=None):
        del user_id
        return values.get(key, default)

    monkeypatch.setattr(config, "get", fake_get)
    return DirectDownloadSource()


def test_direct_search_returns_welib_results_without_annas_archive(monkeypatch):
    source = _source(monkeypatch, _values())
    requested: list[str] = []

    class FakeSession:
        def get(self, url, **_kwargs):
            requested.append(url)
            return SimpleNamespace(status_code=200, text=SEARCH_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())

    releases = source.search(SimpleNamespace(title="The Hobbit"), _plan())

    assert "annas_archive" not in [provider.id for provider in registry.PROVIDER_TYPES]
    assert len(releases) == 1
    assert releases[0].source == "direct_download"
    assert releases[0].source_id == f"welib:{WANTED}"
    assert releases[0].extra["direct_download_provider"] == "welib"
    assert releases[0].download_url == f"https://welib.test/md5/{WANTED}"
    assert source.last_search_type == "manual"
    assert requested == ["https://welib.test/search?q=The+Hobbit"]


def test_search_info_comes_from_the_first_provider_with_results(monkeypatch):
    class FirstProvider:
        id = "first"
        display_name = "First"
        last_search_type = "manual"
        total_results = 2

        def is_enabled(self):
            return True

        def search(self, *_args, **_kwargs):
            return [
                BrowseRecord(
                    id="first:1",
                    title="First",
                    source="direct_download",
                    source_url="https://first.example/book",
                )
            ]

    class SecondProvider:
        id = "second"
        display_name = "Second"
        last_search_type = "isbn"
        total_results = 3

        def is_enabled(self):
            return True

        def search(self, *_args, **_kwargs):
            return [
                BrowseRecord(
                    id="second:1",
                    title="Second",
                    source="direct_download",
                    source_url="https://second.example/book",
                )
            ]

    def fake_get(key, default=None, user_id=None):
        del user_id
        return True if key == "DIRECT_DOWNLOAD_ENABLED" else default

    monkeypatch.setattr(config, "get", fake_get)
    source = DirectDownloadSource()
    source._providers = (FirstProvider(), SecondProvider())

    releases = source.search(SimpleNamespace(title="Example"), SimpleNamespace())

    assert [release.source_id for release in releases] == ["first:1", "second:1"]
    assert source.last_search_type == "manual"
    assert source.total_results == 2


def test_direct_search_returns_oceanofpdf_results_without_annas_archive(monkeypatch):
    from shelfmark.core import mirrors
    from shelfmark.release_sources.direct_download import oceanofpdf as op

    requested: list[str] = []
    page = """<html><head><title>OceanofPDF</title></head><body>
    <a class="genesis-skip-link" href="#genesis-content">Skip</a>
    <main id="genesis-content"><article aria-label="[EPUB] The Hobbit Download">
      <h2 class="entry-title"><a href="/authors/tolkien/pdf-epub-the-hobbit-download/">The Hobbit</a></h2>
      <div class="entry-content"><p>Download by J.R.R. Tolkien. Download The Hobbit in EPUB format.</p></div>
    </article></main></body></html>"""
    values = _values(
        USE_CF_BYPASS=True,
        OCEANOFPDF_MIRROR_URLS=["https://ocean.example"],
        SOURCE_PRIORITY=[{"id": "oceanofpdf", "enabled": True}],
    )
    source = _source(monkeypatch, values)
    monkeypatch.setattr(
        mirrors,
        "_get_config",
        lambda: {"OCEANOFPDF_MIRROR_URLS": ["https://ocean.example"]},
    )
    monkeypatch.setattr(op.network, "AAMirrorSelector", lambda: SimpleNamespace(last_failure=None))

    def fake_html_get_page(url, *_args, **_kwargs):
        requested.append(url)
        return page

    monkeypatch.setattr(op.downloader, "html_get_page", fake_html_get_page)

    releases = source.search(SimpleNamespace(title="The Hobbit"), _plan())

    assert len(releases) == 1
    assert releases[0].source == "direct_download"
    assert releases[0].source_id.startswith("oceanofpdf:")
    assert releases[0].extra["direct_download_provider"] == "oceanofpdf"
    assert releases[0].format == "epub"
    assert (
        releases[0].download_url
        == "https://ocean.example/authors/tolkien/pdf-epub-the-hobbit-download/"
    )
    assert requested == ["https://ocean.example/?s=The+Hobbit"]


def test_search_info_comes_from_the_provider_that_answered(monkeypatch):
    class FailingProvider:
        id = "failing"
        display_name = "Failing"

        def is_enabled(self):
            return True

        def search(self, *_args, **_kwargs):
            raise RuntimeError("down")

    class AnsweringProvider:
        id = "answering"
        display_name = "Answering"
        last_search_type = "isbn"
        total_results = 3

        def is_enabled(self):
            return True

        def search(self, *_args, **_kwargs):
            return [
                BrowseRecord(
                    id="answering:1",
                    title="Example",
                    source="direct_download",
                    source_url="https://answering.example/book",
                )
            ]

    def fake_get(key, default=None, user_id=None):
        del user_id
        return True if key == "DIRECT_DOWNLOAD_ENABLED" else default

    monkeypatch.setattr(config, "get", fake_get)
    source = DirectDownloadSource()
    source._providers = (FailingProvider(), AnsweringProvider())

    releases = source.search(SimpleNamespace(title="Example"), SimpleNamespace())

    assert [release.source_id for release in releases] == ["answering:1"]
    assert source.last_search_type == "isbn"
    assert source.total_results == 3
