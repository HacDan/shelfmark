import json
from io import BytesIO
from threading import Event
from types import SimpleNamespace

import pytest

from shelfmark.core.models import SearchFilters
from shelfmark.release_sources.direct_download import registry, welib

WANTED = "06f35f78072e0eeb802a2c3d82807006"
OTHER = "412b379c6e29e2aaaa6145352e4857fc"
SLOW_URL = f"https://welib.test/slow_download/{WANTED}/0/0"
CDN_URL = f"https://cdn.example/files/{WANTED}/book.pdf?sig=abc"

SEARCH_HTML = """
<div class="book-list">
  <div class="book-card">
    <a href="/md5/06f35f78072e0eeb802a2c3d82807006"><h2>The Hobbit</h2></a>
    <a href="/search?q=Tolkien%2C%20J.R.R.">Tolkien, J.R.R.</a>
    <div class="mb-1 overflow-x-auto">
      <span class="uppercase">epub · PDF</span>
      <span>· English</span>
      <span>· 2009</span>
      <span>· 2.2 MB</span>
    </div>
    <img src="/cover.jpg" alt="cover">
  </div>
  <div class="book-card">
    <a href="/md5/412b379c6e29e2aaaa6145352e4857fc"><h2>Other Book</h2></a>
    <a href="/search?q=Other%20Author">Other Author</a>
    <div class="mb-1 overflow-x-auto">
      <span class="uppercase">PDF</span>
      <span>· French</span>
      <span>· 2020</span>
      <span>· 1.1 MB</span>
    </div>
  </div>
</div>
"""

BOOK_HTML = f"""
<main>
  <nav><a href="/search?q=Fantasy">Fantasy</a></nav>
  <div class="flex flex-col mb-4">
    <h1><a href="/search?q=The%20Hobbit">search icon</a>The Hobbit</h1>
    <a href="/search?q=Tolkien%2C%20J.R.R.">Tolkien, J.R.R.</a>
  </div>
  <div class="grid grid-cols-1">
    <div class="flex justify-between py-2 border-b">
      <span class="text-gray-500">date open sourced</span><span>2021-01-01</span>
    </div>
    <div class="flex justify-between py-2 border-b">
      <span class="text-gray-500">Language:</span><span>English</span>
    </div>
    <div class="flex justify-between py-2 border-b">
      <span class="text-gray-500">Filetype:</span><span>pdf, 1.1 MB</span>
    </div>
    <div class="flex justify-between py-2 border-b">
      <span class="text-gray-500">Publisher:</span><san></san>
    </div>
    <div class="flex justify-between py-2 border-b">
      <span class="text-gray-500">Year published:</span><span>1937</span>
    </div>
  </div>
  <div id="md5-panel-downloads">
    <div class="mt-8 mb-4 rounded-md">
      <ul>
        <li><strong>EPUB:</strong><a href="/fast_download/{WANTED}/0/0">Fast</a>
            <a href="/auto_download/{WANTED}/0/0">Auto</a></li>
        <li><strong>PDF:</strong><a href="/slow_download/{WANTED}/0/0">Slow</a></li>
      </ul>
    </div>
  </div>
  <meta property="og:image" content="https://img.example/cover.jpg">
</main>
"""


@pytest.fixture(autouse=True)
def _clear_welib_cookie_store(monkeypatch):
    from shelfmark.bypass import cookie_store
    from shelfmark.release_sources.direct_download import mirror_pool

    monkeypatch.setattr(cookie_store, "_cf_cookies", {})
    monkeypatch.setattr(cookie_store, "_cf_user_agents", {})
    monkeypatch.setattr(welib, "_last_configured_sessions", {})
    monkeypatch.setattr(mirror_pool, "_last_good_mirror", {})


def _configure(monkeypatch, *, session="session-value"):
    values = {
        "DIRECT_DOWNLOAD_ENABLED": True,
        "WELIB_SESSION": session,
        "WELIB_MIRROR_URLS": ["https://welib.test"],
        "SOURCE_PRIORITY": [{"id": "welib", "enabled": True}],
    }

    def fake_get(key, default=None, user_id=None):
        del user_id
        return values.get(key, default)

    monkeypatch.setattr(welib.config, "get", fake_get)
    return values


def test_registry_keeps_legacy_annas_archive_but_does_not_search_it():
    assert [provider.id for provider in registry.create_providers()] == [
        "welib",
        "zlib",
        "oceanofpdf",
    ]

    legacy = registry.provider_by_id("annas_archive")
    assert legacy is not None
    assert legacy.id == "annas_archive"

    from shelfmark.release_sources.direct_download.annas_archive import AnnasArchiveProvider

    raw_md5 = registry.provider_for_record(
        SimpleNamespace(id=WANTED, source_url="", source="direct_download")
    )
    assert isinstance(raw_md5, AnnasArchiveProvider)
    assert raw_md5.id == "annas_archive"

    prefixed = registry.provider_for_record(
        SimpleNamespace(id=f"welib:{WANTED}", source_url="", source="direct_download")
    )
    assert prefixed is not None
    assert prefixed.id == "welib"


def test_cookie_parser_uses_only_session_and_never_download_token(monkeypatch):
    values = _configure(monkeypatch, session=f'other=1; session="{WANTED}"; download_token=nope')
    assert welib._session_cookie_value() == WANTED

    values["WELIB_SESSION"] = f"session={OTHER}"
    assert welib._session_cookie_value() == OTHER

    values["WELIB_SESSION"] = "Cookie: session=plain; download_token=secret"
    assert welib._session_cookie_value() == "plain"

    values["WELIB_SESSION"] = ""
    values["WELIB_DOWNLOAD_TOKEN"] = "token-must-not-be-used"
    assert welib._session_cookie_value() is None


def test_search_parser_uses_card_selectors_and_welib_ids():
    records = welib.parse_search_results(
        SEARCH_HTML,
        SearchFilters(format=["pdf"], lang=["en"]),
        base_url="https://welib.test",
    )

    assert [(record.id, record.format) for record in records] == [
        (f"welib:{WANTED}", "pdf"),
    ]
    record = records[0]
    assert record.title == "The Hobbit"
    assert record.author == "Tolkien, J.R.R."
    assert record.language == "en"
    assert record.year == "2009"
    assert record.size == "2.2 MB"
    assert record.source_url == f"https://welib.test/md5/{WANTED}"
    assert record.preview == "https://welib.test/cover.jpg"


def test_book_parser_handles_malformed_publisher_and_breadcrumb():
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")

    assert record.id == f"welib:{WANTED}"
    assert record.title == "The Hobbit"
    assert record.author == "Tolkien, J.R.R."
    assert record.language == "en"
    assert record.format == "pdf"
    assert record.size == "1.1 MB"
    assert record.publisher is None
    assert record.year == "1937"
    assert record.preview == "https://img.example/cover.jpg"


def test_get_record_fetches_book_page_and_reports_captcha(monkeypatch):
    _configure(monkeypatch)

    class BookSession:
        def get(self, url, **_kwargs):
            return SimpleNamespace(status_code=200, text=BOOK_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: BookSession())
    record = welib.WelibProvider().get_record(f"welib:{WANTED}")

    assert record is not None
    assert record.id == f"welib:{WANTED}"
    assert record.title == "The Hobbit"
    assert record.author == "Tolkien, J.R.R."
    assert record.format == "pdf"
    assert record.source_url == f"https://welib.test/md5/{WANTED}"

    class CaptchaSession:
        def get(self, url, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text="<html><title>Verify you are human</title><div class='h-captcha'></div></html>",
                url=url,
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: CaptchaSession())
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: False)
    with pytest.raises(welib.DirectDownloadUnavailableError, match="CAPTCHA"):
        welib.WelibProvider().get_record(WANTED)


def test_download_reports_captcha_reason_instead_of_generic_failure(monkeypatch, tmp_path):
    _configure(monkeypatch)

    class CaptchaSession:
        def get(self, url, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text="<html><title>Verify you are human</title><div class='h-captcha'></div></html>",
                url=url,
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: CaptchaSession())
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: False)
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    destination = tmp_path / "book.pdf"

    with pytest.raises(welib.DirectDownloadUnavailableError, match="CAPTCHA"):
        welib.WelibProvider().download(record, destination, None, Event(), None)

    assert not destination.exists()


def test_slow_link_selection_uses_md5_format_and_ignores_other_paths():
    assert (
        welib.find_slow_download_url(BOOK_HTML, WANTED, "pdf", base_url="https://welib.test")
        == SLOW_URL
    )
    assert (
        welib.find_slow_download_url(BOOK_HTML, WANTED, "epub", base_url="https://welib.test")
        is None
    )
    assert (
        welib.find_slow_download_url(BOOK_HTML, OTHER, "pdf", base_url="https://welib.test") is None
    )


def _search_plan():
    return SimpleNamespace(
        manual_query="The Hobbit",
        primary_query=None,
        source_filters=None,
        languages=["en"],
        isbn_candidates=[],
        author="",
        title_variants=[],
        grouped_title_variants=[],
    )


def test_search_sends_explicit_session_cookie_and_solves_captcha_with_bypasser(monkeypatch):
    from shelfmark.bypass import cookie_store

    _configure(monkeypatch)
    calls = []

    class FakeSession:
        def __init__(self, response):
            self.response = response

        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            return self.response(url, kwargs)

    def normal_response(url, _kwargs):
        return SimpleNamespace(status_code=200, text=SEARCH_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession(normal_response))
    monkeypatch.setattr(
        welib.downloader,
        "get_bypassed_page",
        lambda *_args, **_kwargs: pytest.fail("No CAPTCHA, so no bypasser call"),
    )

    records = welib.WelibProvider().search(SimpleNamespace(), _search_plan())

    assert len(records) == 1
    assert calls
    assert calls[0][0] == "https://welib.test/search?q=The+Hobbit"
    assert calls[0][1]["cookies"] == {"session": "session-value"}
    assert calls[0][1]["allow_redirects"] is False

    # CAPTCHA redirect: the bypasser gets the original URL and the rotated session.
    calls.clear()

    def captcha_response(url, _kwargs):
        return SimpleNamespace(
            status_code=302,
            headers={"Location": "/verify_captcha"},
            cookies={"session": "rotated-session"},
            text="",
            url=url,
        )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession(captcha_response))
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: True)
    bypass_calls = []

    def fake_bypassed(
        url,
        selector,
        cancel,
        *,
        cookies,
        status_callback,
        force_internal=False,
        allow_hcaptcha_solver=False,
    ):
        bypass_calls.append((url, selector, cancel, cookies, force_internal, allow_hcaptcha_solver))
        cookie_store.store_extracted_cookies(
            url=url,
            cookies=[
                {"name": "session", "value": "verified-session", "domain": ".welib.test"},
                {"name": "__cf_bm", "value": "third-party", "domain": ".hcaptcha.com"},
            ],
        )
        return SEARCH_HTML

    monkeypatch.setattr(welib.downloader, "get_bypassed_page", fake_bypassed)

    records = welib.WelibProvider().search(SimpleNamespace(), _search_plan())

    assert len(records) == 1
    assert bypass_calls[0][0] == "https://welib.test/search?q=The+Hobbit"
    assert bypass_calls[0][3] == {"session": "rotated-session"}
    assert bypass_calls[0][4] is True
    assert bypass_calls[0][5] is True
    assert cookie_store.get_cf_cookies_for_domain("welib.test") == {"session": "verified-session"}

    # Later requests reuse the verified session and never the hCaptcha cookie.
    calls.clear()
    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession(normal_response))
    welib.WelibProvider().search(SimpleNamespace(), _search_plan())
    assert calls[0][1]["cookies"] == {"session": "verified-session"}


def test_changed_session_seed_replaces_remembered_verified_session(monkeypatch):
    from shelfmark.bypass import cookie_store

    values = _configure(monkeypatch)
    assert welib._request_cookies("old-seed") == {"session": "old-seed"}
    cookie_store.store_extracted_cookies(
        url="https://welib.test/verify_captcha",
        cookies=[{"name": "session", "value": "verified", "domain": ".welib.test"}],
    )
    assert welib._request_cookies("old-seed") == {"session": "verified"}

    values["WELIB_SESSION"] = "new-seed"
    assert welib._session_cookie_value() == "new-seed"
    assert welib._request_cookies("new-seed") == {"session": "new-seed"}
    assert cookie_store.get_cf_cookies_for_domain("welib.test") == {}


def test_captcha_without_working_bypasser_is_unavailable(monkeypatch):
    _configure(monkeypatch)

    class CaptchaSession:
        def get(self, url, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text="<html><title>Verify you are human</title><div class='h-captcha'></div></html>",
                url=url,
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: CaptchaSession())
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: False)
    with pytest.raises(welib.DirectDownloadUnavailableError, match="CAPTCHA"):
        welib.WelibProvider().search(SimpleNamespace(), _search_plan())

    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: True)

    def failing_bypass(*_args, **_kwargs):
        raise welib.ChallengeNotSolvedError("manual challenge")

    monkeypatch.setattr(welib.downloader, "get_bypassed_page", failing_bypass)
    with pytest.raises(welib.DirectDownloadUnavailableError, match="CAPTCHA"):
        welib.WelibProvider().search(SimpleNamespace(), _search_plan())


def test_fetch_html_uses_stored_bypass_user_agent(monkeypatch):
    _configure(monkeypatch)
    seen_headers = []

    class FakeSession:
        def get(self, url, **kwargs):
            seen_headers.append(kwargs["headers"])
            return SimpleNamespace(status_code=200, text="<html>ok</html>", url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    monkeypatch.setattr(
        welib.downloader,
        "get_cf_user_agent_for_domain",
        lambda host: "Solver-UA" if host == "welib.test" else None,
    )

    html, _ = welib._fetch_html(
        "https://welib.test/search?q=test",
        "session-value",
        base_url="https://welib.test",
    )

    assert html == "<html>ok</html>"
    assert seen_headers == [
        {
            "User-Agent": "Solver-UA",
            "Accept-Language": welib.downloader.DOWNLOAD_HEADERS["Accept-Language"],
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
    ]


def test_download_waits_for_countdown_and_fetches_cdn_without_cookie(monkeypatch, tmp_path):
    _configure(monkeypatch)
    slow_calls = 0
    page_calls = []
    sleeps = []

    class FakeSession:
        def get(self, url, **kwargs):
            nonlocal slow_calls
            page_calls.append((url, kwargs))
            if url == f"https://welib.test/md5/{WANTED}":
                return SimpleNamespace(status_code=200, text=BOOK_HTML, url=url)
            slow_calls += 1
            if slow_calls == 1:
                body = (
                    "<html><div class='js-partner-countdown'>2</div>"
                    "<script>const waitSeconds = 2;</script></html>"
                )
            else:
                body = (
                    f"<a class='js-partner-download-link' href='{CDN_URL}'>"
                    "📚 Download ( PDF )</a>"
                    f"<a class='js-partner-download-link' href='/auto_download/{WANTED}/0/0'>Auto</a>"
                )
            return SimpleNamespace(status_code=200, text=body, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    monkeypatch.setattr(welib.time, "sleep", sleeps.append)

    cdn_calls = []

    def fake_download_url(url, *args, **kwargs):
        cdn_calls.append((url, args, kwargs))
        return BytesIO(b"%PDF-1.3 test")

    monkeypatch.setattr(welib.downloader, "download_url", fake_download_url)

    destination = tmp_path / "book.pdf"
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    result = welib.WelibProvider().download(record, destination, None, Event(), None)

    assert result == CDN_URL
    assert slow_calls == 2
    assert page_calls
    assert all(kwargs["cookies"] == {"session": "session-value"} for _url, kwargs in page_calls)
    assert len(cdn_calls) == 1
    assert sleeps == [1, 1, 1]
    assert cdn_calls[0][0] == CDN_URL
    assert "cookies" not in cdn_calls[0][2]
    assert cdn_calls[0][2]["use_cf_cookies"] is False
    assert cdn_calls[0][2]["referer"] == SLOW_URL
    assert destination.read_bytes() == b"%PDF-1.3 test"


def test_download_solves_book_page_captcha_with_solver_scope(monkeypatch, tmp_path):
    _configure(monkeypatch)
    bypass_calls = []

    class CaptchaThenBookSession:
        def get(self, url, **_kwargs):
            if url == f"https://welib.test/md5/{WANTED}":
                return SimpleNamespace(
                    status_code=200,
                    text="<html><title>Verify you are human</title><div class='h-captcha'></div></html>",
                    url=url,
                )
            if url == SLOW_URL:
                return SimpleNamespace(
                    status_code=200,
                    text=(
                        f"<a class='js-partner-download-link' href='{CDN_URL}'>Download ( PDF )</a>"
                    ),
                    url=url,
                )
            raise AssertionError(url)

    def fake_bypassed(
        url,
        selector,
        cancel,
        *,
        cookies,
        status_callback,
        force_internal=False,
        allow_hcaptcha_solver=False,
    ):
        del selector, cancel, status_callback
        bypass_calls.append((url, cookies, force_internal, allow_hcaptcha_solver))
        return BOOK_HTML

    monkeypatch.setattr(welib.network, "get_public_session", lambda: CaptchaThenBookSession())
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: True)
    monkeypatch.setattr(welib.downloader, "get_bypassed_page", fake_bypassed)
    monkeypatch.setattr(
        welib.downloader,
        "download_url",
        lambda *_args, **_kwargs: BytesIO(b"%PDF-1.3 test"),
    )

    destination = tmp_path / "book.pdf"
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    result = welib.WelibProvider().download(record, destination, None, Event(), None)

    assert result == CDN_URL
    assert bypass_calls == [
        (
            f"https://welib.test/md5/{WANTED}",
            {"session": "session-value"},
            True,
            True,
        )
    ]
    assert destination.read_bytes() == b"%PDF-1.3 test"


def test_download_uses_member_api_and_skips_slow_pages(monkeypatch, tmp_path):
    values = _configure(monkeypatch)
    values["WELIB_SECRET_KEY"] = "member-secret"
    api_calls = []
    cdn_calls = []
    statuses = []

    class ApiSession:
        def get(self, url, **kwargs):
            api_calls.append((url, kwargs))
            return SimpleNamespace(
                status_code=200, text=json.dumps({"download_url": CDN_URL}), url=url
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: ApiSession())
    monkeypatch.setattr(
        welib, "_fetch_html", lambda *_args, **_kwargs: pytest.fail("slow page fetched")
    )

    def fake_download_url(url, *args, **kwargs):
        cdn_calls.append((url, args, kwargs))
        return BytesIO(b"%PDF-1.3 fast")

    monkeypatch.setattr(welib.downloader, "download_url", fake_download_url)
    destination = tmp_path / "book.pdf"
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    result = welib.WelibProvider().download(
        record,
        destination,
        None,
        Event(),
        lambda state, message: statuses.append((state, message)),
    )

    assert result == CDN_URL
    assert api_calls[0][0] == "https://welib.test/dyn/api/fast_download.json"
    assert api_calls[0][1]["params"] == {"md5": WANTED, "key": "member-secret"}
    assert api_calls[0][1]["headers"]["Accept"] == "application/json"
    assert api_calls[0][1]["allow_redirects"] is False
    assert len(cdn_calls) == 1
    assert cdn_calls[0][0] == CDN_URL
    assert cdn_calls[0][2]["referer"] == f"https://welib.test/md5/{WANTED}"
    assert cdn_calls[0][2]["use_cf_cookies"] is False
    assert destination.read_bytes() == b"%PDF-1.3 fast"
    assert all("member-secret" not in message for _state, message in statuses)


def test_download_falls_back_to_slow_page_when_member_api_fails(monkeypatch, tmp_path):
    values = _configure(monkeypatch)
    values["WELIB_SECRET_KEY"] = "rejected-key"
    urls = []

    class FakeSession:
        def get(self, url, **kwargs):
            urls.append((url, kwargs))
            if url == "https://welib.test/dyn/api/fast_download.json":
                return SimpleNamespace(
                    status_code=200,
                    text=json.dumps({"download_url": None, "error": "quota_exceeded"}),
                    url=url,
                )
            if url == f"https://welib.test/md5/{WANTED}":
                return SimpleNamespace(status_code=200, text=BOOK_HTML, url=url)
            if url == SLOW_URL:
                return SimpleNamespace(
                    status_code=200,
                    text=(
                        f"<a class='js-partner-download-link' href='{CDN_URL}'>"
                        "📚 Download ( PDF )</a>"
                    ),
                    url=url,
                )
            raise AssertionError(url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    monkeypatch.setattr(
        welib.downloader,
        "download_url",
        lambda *_args, **_kwargs: BytesIO(b"%PDF-1.3 slow"),
    )

    destination = tmp_path / "book.pdf"
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    result = welib.WelibProvider().download(record, destination, None, Event(), None)

    assert result == CDN_URL
    assert urls[0][0] == "https://welib.test/dyn/api/fast_download.json"
    assert urls[1][0] == f"https://welib.test/md5/{WANTED}"
    assert urls[2][0] == SLOW_URL
    assert destination.read_bytes() == b"%PDF-1.3 slow"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (SimpleNamespace(status_code=302, text=""), "redirected"),
        (SimpleNamespace(status_code=403, text="denied"), "HTTP 403"),
        (SimpleNamespace(status_code=200, text="<html>not json</html>"), "non-JSON"),
        (SimpleNamespace(status_code=200, text="[]"), "unexpected response"),
        (
            SimpleNamespace(status_code=200, text=json.dumps({"download_url": None})),
            "no download URL",
        ),
        (
            SimpleNamespace(
                status_code=200, text=json.dumps({"download_url": "http://cdn.example/file"})
            ),
            "non-HTTPS",
        ),
    ],
)
def test_fast_download_api_rejects_bad_responses(monkeypatch, response, message):
    warnings = []
    monkeypatch.setattr(
        welib.logger,
        "warning",
        lambda template, *args: warnings.append(template % args if args else template),
    )

    class FakeSession:
        def get(self, url, **kwargs):
            del url, kwargs
            return response

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())

    result = welib._fetch_fast_download_url("https://welib.test", WANTED, "member-secret")

    assert result is None
    assert any(message in warning for warning in warnings)


def test_fast_download_api_request_error_redacts_secret(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        welib.logger,
        "warning",
        lambda template, *args: warnings.append(template % args if args else template),
    )
    secret = "member+secret/with?symbols"
    encoded = welib.quote_plus(secret)

    class FailingSession:
        def get(self, url, **kwargs):
            del kwargs
            raise welib.requests.exceptions.ConnectionError(
                f"failed {url}?md5={WANTED}&key={encoded}"
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FailingSession())

    result = welib._fetch_fast_download_url("https://welib.test", WANTED, secret)

    assert result is None
    joined = " ".join(warnings)
    assert secret not in joined
    assert encoded not in joined
    assert "key=REDACTED" in joined


def test_fast_download_api_error_payload_redacts_secret(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        welib.logger,
        "warning",
        lambda template, *args: warnings.append(template % args if args else template),
    )
    secret = "member-secret"

    class FakeSession:
        def get(self, url, **kwargs):
            del url, kwargs
            return SimpleNamespace(
                status_code=200,
                text=json.dumps({"error": f"bad key {secret} (key={secret})"}),
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())

    result = welib._fetch_fast_download_url("https://welib.test", WANTED, secret)

    assert result is None
    joined = " ".join(warnings)
    assert secret not in joined
    assert "REDACTED" in joined


def test_download_falls_back_to_slow_page_when_fast_cdn_download_fails(monkeypatch, tmp_path):
    values = _configure(monkeypatch)
    values["WELIB_SECRET_KEY"] = "member-secret"
    download_calls = []

    class FakeSession:
        def get(self, url, **kwargs):
            if url == "https://welib.test/dyn/api/fast_download.json":
                return SimpleNamespace(
                    status_code=200,
                    text=json.dumps({"download_url": CDN_URL}),
                    url=url,
                )
            if url == f"https://welib.test/md5/{WANTED}":
                return SimpleNamespace(status_code=200, text=BOOK_HTML, url=url)
            if url == SLOW_URL:
                return SimpleNamespace(
                    status_code=200,
                    text=(
                        f"<a class='js-partner-download-link' href='{CDN_URL}'>"
                        "📚 Download ( PDF )</a>"
                    ),
                    url=url,
                )
            raise AssertionError(url)

    def fake_download_url(url, *args, **kwargs):
        del args, kwargs
        download_calls.append(url)
        if len(download_calls) == 1:
            return BytesIO(b"<!doctype html><html>challenge</html>")
        return BytesIO(b"%PDF-1.3 slow")

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    monkeypatch.setattr(welib.downloader, "download_url", fake_download_url)

    destination = tmp_path / "book.pdf"
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://welib.test")
    result = welib.WelibProvider().download(record, destination, None, Event(), None)

    assert result == CDN_URL
    assert download_calls == [CDN_URL, CDN_URL]
    assert destination.read_bytes() == b"%PDF-1.3 slow"


def test_search_fails_over_to_next_mirror_and_remembers_it(monkeypatch):
    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = ["https://dead.test", "https://live.test"]
    calls = []

    class FakeSession:
        def get(self, url, **kwargs):
            calls.append((url, kwargs["cookies"]))
            if url.startswith("https://dead.test/"):
                raise welib.requests.exceptions.ConnectionError("dead mirror")
            return SimpleNamespace(status_code=200, text=SEARCH_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    provider = welib.WelibProvider()

    records = provider.search(SimpleNamespace(), _search_plan())

    assert records
    assert all(record.source_url == f"https://live.test/md5/{WANTED}" for record in records)
    assert records[0].preview == "https://live.test/cover.jpg"
    assert [url for url, _cookies in calls] == [
        "https://dead.test/search?q=The+Hobbit",
        "https://live.test/search?q=The+Hobbit",
    ]
    assert calls[1][1] == {"session": "session-value"}

    # The mirror that answered is tried first on the next search.
    calls.clear()
    provider.search(SimpleNamespace(), _search_plan())
    assert calls[0][0] == "https://live.test/search?q=The+Hobbit"


def test_provider_handles_any_configured_mirror(monkeypatch):
    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = ["https://primary.test", "https://backup.test"]
    provider = welib.WelibProvider()

    assert provider.handles("https://primary.test/md5/" + WANTED)
    assert provider.handles("https://backup.test/md5/" + WANTED)
    assert not provider.handles("https://annas-archive.example/md5/" + WANTED)


def test_search_skips_a_mirror_that_returns_an_error_page(monkeypatch):
    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = ["https://error.test", "https://live.test"]

    class FakeSession:
        def get(self, url, **kwargs):
            if url.startswith("https://error.test/"):
                return SimpleNamespace(
                    status_code=200,
                    text="<html><head><title>Error</title></head><body>Something went wrong</body></html>",
                    url=url,
                )
            return SimpleNamespace(status_code=200, text=SEARCH_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())

    records = welib.WelibProvider().search(SimpleNamespace(), _search_plan())

    assert records
    assert all(record.source_url == f"https://live.test/md5/{WANTED}" for record in records)


def test_search_reports_every_mirror_when_none_answers(monkeypatch):
    from shelfmark.release_sources.direct_download import mirror_pool

    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = [
        "https://dead.test",
        "https://parked.test",
        "https://error.test",
    ]

    class FakeSession:
        def get(self, url, **kwargs):
            if url.startswith("https://dead.test/"):
                raise welib.requests.exceptions.ConnectionError("connection refused")
            if url.startswith("https://error.test/"):
                return SimpleNamespace(
                    status_code=200,
                    text="<html><head><title>Error</title></head><body>Something went wrong</body></html>",
                    url=url,
                )
            return SimpleNamespace(
                status_code=200,
                text="<html><title>Domain for sale</title><body>Buy this domain</body></html>",
                url=url,
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())
    mirror_pool.mark_working_mirror("welib", "https://dead.test")

    with pytest.raises(welib.DirectDownloadUnavailableError) as excinfo:
        welib.WelibProvider().search(SimpleNamespace(), _search_plan())

    message = str(excinfo.value)
    assert "Unable to search Welib on any configured mirror" in message
    assert "https://dead.test" in message
    assert "https://parked.test" in message
    assert "https://error.test" in message
    assert "parked" in message
    assert "error page" in message
    assert mirror_pool._last_good_mirror.get("welib") is None


def test_get_record_fails_over_to_next_mirror(monkeypatch):
    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = ["https://dead.test", "https://live.test"]

    class FakeSession:
        def get(self, url, **kwargs):
            if url.startswith("https://dead.test/"):
                raise welib.requests.exceptions.ConnectionError("dead mirror")
            return SimpleNamespace(status_code=200, text=BOOK_HTML, url=url)

    monkeypatch.setattr(welib.network, "get_public_session", lambda: FakeSession())

    record = welib.WelibProvider().get_record(WANTED)

    assert record is not None
    assert record.source_url == f"https://live.test/md5/{WANTED}"


def test_download_accepts_a_record_from_a_configured_backup_mirror(monkeypatch, tmp_path):
    values = _configure(monkeypatch)
    values["WELIB_MIRROR_URLS"] = ["https://primary.test", "https://backup.test"]

    class CaptchaSession:
        def get(self, url, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text="<html><title>Verify you are human</title><div class='h-captcha'></div></html>",
                url=url,
            )

    monkeypatch.setattr(welib.network, "get_public_session", lambda: CaptchaSession())
    monkeypatch.setattr(welib.downloader, "is_cf_bypass_enabled", lambda: False)
    record = welib.parse_book_page(BOOK_HTML, WANTED, base_url="https://backup.test")
    assert record.source_url == f"https://backup.test/md5/{WANTED}"

    with pytest.raises(welib.DirectDownloadUnavailableError, match="CAPTCHA"):
        welib.WelibProvider().download(record, tmp_path / "book.pdf", None, Event(), None)


def test_ready_link_rejects_missing_md5_and_forbidden_paths():
    soup_candidates = [
        f"<a class='js-partner-download-link' href='https://cdn.example/{OTHER}/book.pdf'>"
        "Download ( PDF )</a>",
        f"<a class='js-partner-download-link' href='/auto_download/{WANTED}/0/0'>"
        "Download ( PDF )</a>",
        f"<a class='js-partner-download-link' href='http://cdn.example/{WANTED}/book.pdf'>"
        "Download ( PDF )</a>",
    ]
    from bs4 import BeautifulSoup

    for candidate in soup_candidates:
        soup = BeautifulSoup(candidate, "html.parser")
        assert welib._ready_download_url(soup, WANTED, slow_url=SLOW_URL, book_format="pdf") is None
