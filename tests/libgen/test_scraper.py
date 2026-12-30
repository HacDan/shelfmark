"""Tests for the Libgen scraper: results parsing and download-link resolution."""

from unittest.mock import patch

from shelfmark.download.network import get_public_session as _shared_session
from shelfmark.release_sources.libgen import scraper
from tests.libgen import sample_html as html


def test_parse_results_extracts_all_md5_rows():
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    assert records is not None
    assert [r.id for r in records] == [html.MD5_A, html.MD5_B, html.MD5_C, html.MD5_D]


def test_parse_results_full_row_fields():
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    a = records[0]
    assert a.title == "One Piece, Vol. 1"
    assert a.author == "Eiichiro Oda"
    assert a.format == "epub"
    assert a.size == "180 MB"  # &nbsp; normalized to a plain space
    assert a.language == "en"
    assert a.source == "libgen"
    assert a.source_url == f"https://libgen.li/ads.php?md5={html.MD5_A}"


def test_parse_results_md5_scoped_to_mirrors_cell():
    # Row A's Title cell carries a decoy md5-shaped cover URL that appears BEFORE the real
    # md5 in document order; the parser must resolve to the Mirrors-cell md5, not the decoy.
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    assert records[0].id == html.MD5_A
    assert html.DECOY_MD5 not in {r.id for r in records}


def test_parse_results_offtopic_row_survives():
    # No relevance filter: a row that merely name-drops the query is kept, same as AA.
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    assert any(r.id == html.MD5_B and r.format == "cbr" for r in records)


def test_parse_results_compact_rows_have_no_author_or_language():
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    c = next(r for r in records if r.id == html.MD5_C)
    assert c.title == "One Piece 515"
    assert c.format == "cbr"
    assert c.size == "6 MB"
    assert c.author is None
    assert c.language is None


def test_parse_results_comics_not_dropped_by_format():
    records = scraper._parse_results(html.SEARCH_HTML, "https://libgen.li")
    assert {"cbr", "cbz"} <= {r.format for r in records}


def test_parse_results_no_table_returns_none():
    assert scraper._parse_results(html.NO_TABLE_HTML, "https://libgen.li") is None


def test_parse_results_empty_table_returns_empty_list():
    result = scraper._parse_results(html.EMPTY_TABLE_HTML, "https://libgen.li")
    assert result == []
    assert result is not None  # distinct from the no-table case


def test_resolve_download_url_extracts_keyed_get():
    url = scraper.resolve_download_url(html.ADS_HTML, "https://libgen.li")
    assert url == f"https://libgen.li/get.php?md5={html.MD5_A}&key={html.GET_KEY}"


def test_resolve_download_url_missing_get_returns_none():
    assert scraper.resolve_download_url(html.ADS_HTML_NO_GET, "https://libgen.li") is None


def test_fetch_page_sends_same_origin_referer():
    # libgen.li's ads.php returns an empty 200 without a Referer; fetch_page must send a
    # same-origin one or every download-page fetch comes back blank.
    captured = {}

    class FakeResponse:
        status_code = 200
        text = "<html>ok</html>"

    def fake_get(url, **kwargs):
        captured["headers"] = kwargs["headers"]
        return FakeResponse()

    with (
        patch.object(_shared_session(), "get", side_effect=fake_get),
        patch.object(scraper.network, "get_proxies", return_value=None),
        patch.object(scraper.network, "get_ssl_verify", return_value=True),
    ):
        result = scraper.fetch_page("https://libgen.li/ads.php?md5=abc")

    assert result == "<html>ok</html>"
    assert captured["headers"]["Referer"] == "https://libgen.li/"


def test_search_libgen_falls_through_dead_mirror():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return None if "dead" in url else html.SEARCH_HTML

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen(
            "one piece", ["https://dead.example", "https://libgen.li"], max_results=25
        )
    assert len(records) == 4
    assert len(calls) == 2  # dead mirror tried first, then the live one


def test_search_libgen_all_mirrors_dead_returns_empty():
    with patch.object(scraper, "fetch_page", return_value=None):
        assert scraper.search_libgen("q", ["https://a", "https://b"], max_results=25) == []


def test_parse_results_cleans_hidden_title_metadata_and_keeps_unicode():
    records = scraper._parse_results(html.CLEAN_TITLE_HTML, "https://libgen.li")
    assert records is not None
    assert [r.id for r in records] == [html.MD5_E, html.MD5_F, html.MD5_G]
    by_id = {r.id: r for r in records}
    # <b> series label, green ISBN link and <i> edition note are not part of the title.
    assert by_id[html.MD5_E].title == "Les Misérables — Tome 1 : « Fantine »"
    # No separate title link: the comic row uses the series/issue label in <b>.
    assert by_id[html.MD5_F].title == "One Piece #14"
    # File row: gray folder path and resolution are not part of the title.
    assert by_id[html.MD5_G].title == "Zombies Néchronologies — 01 : L'aube"


def test_parse_results_clean_title_row_keeps_other_fields():
    records = scraper._parse_results(html.CLEAN_TITLE_HTML, "https://libgen.li")
    e = records[0]
    assert e.author == "Victor Hugo"
    assert e.format == "epub"
    assert e.size == "12 MB"
    assert e.language == "fr"


def _results_page(count, start=0):
    rows = []
    for i in range(count):
        md5 = f"{start + i:032x}"
        rows.append(
            f"<tr><td>Book {start + i}</td><td>Author</td><td>Pub</td><td>2020</td>"
            f"<td>English</td><td>100</td><td>1 MB</td><td>epub</td>"
            f'<td><a href="/get.php?md5={md5}">Libgen</a></td></tr>'
        )
    return '<table id="tablelibgen"><tr><th>Title</th></tr>' + "".join(rows) + "</table>"


def test_search_libgen_pages_in_25_result_chunks():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return _results_page(25, start=0 if "page=1" in url else 25)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=30)
    assert len(records) == 30
    assert [r.id for r in records] == [f"{i:032x}" for i in range(30)]
    assert len(calls) == 2
    assert "res=25" in calls[0] and "page=1" in calls[0]
    assert "res=25" in calls[1] and "page=2" in calls[1]


def test_search_libgen_stops_on_short_page():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return _results_page(10)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=100)
    assert len(records) == 10
    assert len(calls) == 1


def test_search_libgen_stops_when_page_adds_no_new_records():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return _results_page(25, start=0)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=100)
    assert len(records) == 25
    assert len(calls) == 2  # page 2 repeated page 1, so paging stopped


def test_search_libgen_prefers_mirror_that_answered_previous_page():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        if "dead" in url:
            return None
        return _results_page(25, start=0 if "page=1" in url else 25)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen(
            "q", ["https://dead.example", "https://libgen.li"], max_results=30
        )
    assert len(records) == 30
    assert len(calls) == 3  # dead mirror tried on page 1 only
    assert "dead.example" in calls[0]
    assert "libgen.li" in calls[1] and "page=1" in calls[1]
    assert "libgen.li" in calls[2] and "page=2" in calls[2]


def test_search_libgen_stops_paging_when_deadline_expires():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return _results_page(25)

    with (
        patch.object(scraper, "fetch_page", side_effect=fake_fetch),
        patch.object(scraper.search_deadline, "expired", side_effect=[False, True]),
    ):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=50)
    assert len(records) == 25
    assert len(calls) == 1


def test_search_libgen_exact_page_limit_does_not_fetch_page_two():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        return _results_page(25)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=25)
    assert len(records) == 25
    assert len(calls) == 1


def test_search_libgen_fails_over_on_later_page():
    calls = []

    def fake_fetch(url, timeout=(5, 15)):
        calls.append(url)
        if "page=2" in url and "mirror-a" in url:
            return None
        return _results_page(25, start=0 if "page=1" in url else 25)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen(
            "q", ["https://mirror-a", "https://mirror-b"], max_results=30
        )
    assert len(records) == 30
    assert len(calls) == 3
    assert "mirror-a" in calls[0] and "page=1" in calls[0]
    assert "mirror-a" in calls[1] and "page=2" in calls[1]
    assert "mirror-b" in calls[2] and "page=2" in calls[2]


def test_search_libgen_returns_partial_results_when_later_page_fails():
    def fake_fetch(url, timeout=(5, 15)):
        return _results_page(25, start=0) if "page=1" in url else None

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://a", "https://b"], max_results=50)
    assert len(records) == 25


def test_search_libgen_dedupes_overlapping_pages():
    def fake_fetch(url, timeout=(5, 15)):
        return _results_page(25, start=20 if "page=2" in url else 0)

    with patch.object(scraper, "fetch_page", side_effect=fake_fetch):
        records = scraper.search_libgen("q", ["https://libgen.li"], max_results=50)
    assert len(records) == 45
    assert len({r.id for r in records}) == 45
