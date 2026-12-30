"""Welib search, book-page metadata, and download provider.

Welib access starts with a pasted ``session`` cookie from ``WELIB_SESSION``.
When Welib answers with its hCaptcha page, the protection bypasser solves it in
a browser seeded with that session; the verified Welib cookies are kept in
memory and reused.  Cookies are sent only to configured Welib mirrors, never to
the external CDN.  When ``WELIB_SECRET_KEY`` is set, downloads try WeLib's
member JSON API first and fall back to the slow-download page when the API is
unavailable or rejects the key.  Partner links found on the slow page must not
use ``/fast_download`` or ``/auto_download``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import quote_plus, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

from shelfmark.bypass import (
    BypassCancelledError,
    ChallengeNotSolvedError,
    PageLoadError,
    cookie_store,
)
from shelfmark.bypass.challenge import hcaptcha_marker
from shelfmark.core import search_deadline
from shelfmark.core.config import config
from shelfmark.core.logger import setup_logger
from shelfmark.core.models import SearchFilters
from shelfmark.download import http as downloader
from shelfmark.download import network
from shelfmark.release_sources import BrowseRecord
from shelfmark.release_sources.direct_download.common import (
    DirectDownloadUnavailableError,
    book_matches_requested_languages,
    get_attr,
    get_supported_formats,
    language_alias_to_code,
    normalize_language_token,
    normalize_requested_languages,
    normalize_size,
)
from shelfmark.release_sources.direct_download.mirror_pool import (
    describe_mirror_failures,
    forget_working_mirror,
    mark_working_mirror,
    mirror_for_url,
    normalize_mirrors,
    ordered_mirrors,
    url_matches_base,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from threading import Event

    from shelfmark.core.search_plan import ReleaseSearchPlan
    from shelfmark.metadata_providers import BookMetadata

logger = setup_logger(__name__)

PROVIDER_ID = "welib"
DEFAULT_DISPLAY_NAME = "Welib"
_DEFAULT_WELIB_URL = "https://welib.gl"

_MD5_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
_MD5_PAGE_RE = re.compile(r"/md5/([0-9a-f]{32})(?:/|$)", re.IGNORECASE)
_SLOW_PAGE_RE = re.compile(r"/slow_download/([0-9a-f]{32})(?:/|$)", re.IGNORECASE)
_FORMATS_SPLIT_RE = re.compile(r"\s*[·•]\s*")
_SIZE_CHIP_RE = re.compile(r"^\d+(?:\.\d+)?\s*[KMGT]?B$", re.IGNORECASE)
_YEAR_CHIP_RE = re.compile(r"^\d{4}$")
_COUNTDOWN_SCRIPT_RE = re.compile(r"\bwaitSeconds\s*=\s*(\d+)")
_COUNTDOWN_MAX_SECONDS = 600
_COUNTDOWN_MARGIN_SECONDS = 1
_MAX_COUNTDOWN_ROUNDS = 3
_REQUEST_TIMEOUT = (10, 30)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_DOWNLOAD_LINK_TEXT_RE = re.compile(r"Download\s*\(\s*([A-Za-z0-9]+)\s*\)", re.IGNORECASE)
_CAPTCHA_MESSAGE = "Welib returned a CAPTCHA page that the bypasser did not clear."
_CAPTCHA_DISABLED_MESSAGE = (
    "Welib returned a CAPTCHA page. Turn on Cloudflare bypass in settings to solve it."
)
_BYPASS_EXCEPTIONS = (
    BypassCancelledError,
    ChallengeNotSolvedError,
    PageLoadError,
    RuntimeError,
    ValueError,
    requests.exceptions.RequestException,
)

_HTML_HEADERS = {
    "User-Agent": downloader.DOWNLOAD_HEADERS["User-Agent"],
    "Accept-Language": downloader.DOWNLOAD_HEADERS["Accept-Language"],
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

_JSON_HEADERS = {
    **_HTML_HEADERS,
    "Accept": "application/json",
}


def _html_headers(url: str) -> dict[str, str]:
    """Use the user agent that solved this host's challenge, if one is stored."""
    headers = _HTML_HEADERS.copy()
    stored_ua = downloader.get_cf_user_agent_for_domain(urlparse(url).hostname or "")
    if stored_ua:
        headers["User-Agent"] = stored_ua
    return headers


def _mirrors() -> list[str]:
    """Return every configured Welib mirror URL, in the user's order."""
    from shelfmark.core import mirrors

    return normalize_mirrors(mirrors.get_welib_mirrors())


def _base_url() -> str | None:
    """Return the first configured Welib mirror URL, without a trailing slash."""
    bases = _mirrors()
    return bases[0] if bases else None


def _session_cookie_value() -> str | None:
    """Return the pasted ``session`` cookie value from ``WELIB_SESSION``.

    Accepts the bare value, ``session=<value>``, or a copied Cookie header.
    Other cookie pairs are ignored.  ``WELIB_DOWNLOAD_TOKEN`` is never read.
    """
    raw = config.get("WELIB_SESSION", "")
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None

    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()

    if ";" in value:
        for part in value.split(";"):
            name, separator, cookie_value = part.strip().partition("=")
            if separator and name.strip().lower() == "session":
                cleaned = cookie_value.strip().strip('"')
                return cleaned or None
        return None

    if value.lower().startswith("session="):
        cleaned = value.split("=", 1)[1].strip().strip('"')
        return cleaned or None

    return value.strip('"') or None


def _secret_key_value() -> str | None:
    """Return the member API secret key from ``WELIB_SECRET_KEY``, or None."""
    raw = config.get("WELIB_SECRET_KEY", "")
    if not isinstance(raw, str):
        return None
    value = raw.strip().strip('"')
    return value or None


def _redact_secret(text: str, secret_key: str) -> str:
    """Hide the member secret key in a message before it is logged."""
    message = text.replace(secret_key, "REDACTED") if secret_key else text
    return re.sub(r"([?&]key=)[^&\s]+", r"\1REDACTED", message)


def _fetch_fast_download_url(
    base_url: str,
    md5: str,
    secret_key: str,
    cancel_flag: Event | None = None,
    status_callback: Callable[[str, str | None], None] | None = None,
) -> str | None:
    """Ask Welib's member JSON API for a time-limited download URL.

    Returns None on any failure so the caller can fall back to the slow page.
    """
    if cancel_flag is not None and cancel_flag.is_set():
        return None
    api_url = f"{base_url.rstrip('/')}/dyn/api/fast_download.json"
    if not _is_welib_url(api_url, base_url):
        logger.warning("Refusing to call a non-Welib API URL: %s", api_url)
        return None
    if status_callback:
        status_callback("resolving", "Fetching Welib fast download link")

    try:
        response = network.get_public_session().get(
            api_url,
            params={"md5": md5, "key": secret_key},
            headers=_JSON_HEADERS.copy(),
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as exc:
        message = _redact_secret(str(exc), secret_key)
        logger.warning("Welib fast download API request failed: %s", message)
        return None

    status_code = getattr(response, "status_code", 0)
    if status_code in _REDIRECT_STATUSES:
        logger.warning("Welib fast download API redirected (status %s)", status_code)
        return None
    if status_code >= 400:
        logger.warning("Welib fast download API returned HTTP %s", status_code)
        return None

    try:
        payload = json.loads(getattr(response, "text", "") or "")
    except TypeError, ValueError:
        logger.warning("Welib fast download API returned a non-JSON response")
        return None
    if not isinstance(payload, dict):
        logger.warning("Welib fast download API returned an unexpected response")
        return None
    error = payload.get("error")
    if error:
        logger.warning(
            "Welib fast download API rejected the request: %s",
            _redact_secret(str(error), secret_key),
        )
        return None

    download_url = payload.get("download_url")
    if not isinstance(download_url, str) or not download_url.strip():
        logger.warning("Welib fast download API returned no download URL")
        return None
    absolute = urljoin(api_url, download_url.strip())
    try:
        parsed = urlparse(absolute)
    except ValueError:
        logger.warning("Welib fast download API returned an invalid URL")
        return None
    if parsed.scheme != "https":
        logger.warning("Welib fast download API returned a non-HTTPS URL")
        return None
    return absolute


def _is_switched_on() -> bool:
    """Whether Welib's slow-source toggle is on.

    ``None`` means nothing is saved, so the field default applies.  A saved
    list with no Welib entry shows as off in Settings, so it counts as off.
    """
    entries = config.get("SOURCE_PRIORITY")
    if not isinstance(entries, list):
        return True
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id") == PROVIDER_ID:
            return bool(entry.get("enabled", True))
    return False


def _is_welib_url(url: str, base_url: str | None = None) -> bool:
    """Return True only for a URL on a configured Welib host."""
    if base_url:
        return url_matches_base(url, base_url)
    return mirror_for_url(url, _mirrors()) is not None


def _site_base(base_url: str | None = None) -> str:
    return (base_url or _base_url() or _DEFAULT_WELIB_URL).rstrip("/")


def _book_url(md5: str, base_url: str | None = None) -> str:
    return f"{_site_base(base_url)}/md5/{md5}"


def _normalize_md5(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate.lower().startswith(f"{PROVIDER_ID}:"):
        candidate = candidate.split(":", 1)[1].strip()
    if _MD5_RE.fullmatch(candidate):
        return candidate.lower()
    match = _MD5_PAGE_RE.search(candidate)
    return match.group(1).lower() if match else None


def _md5_from_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        path = urlparse(url).path
    except ValueError:
        return None
    match = _MD5_PAGE_RE.search(path)
    return match.group(1).lower() if match else None


def _normalize_text(value: str | None) -> str:
    return " ".join((value or "").split())


def _text(tag: Tag | None) -> str | None:
    if tag is None:
        return None
    value = _normalize_text(tag.get_text(" ", strip=True))
    return value or None


def _title_text(tag: Tag | None) -> str | None:
    """Read a heading while ignoring a nested search-icon anchor's text."""
    if tag is None:
        return None
    parts: list[str] = []
    for child in tag.children:
        if isinstance(child, Tag):
            if child.name == "a":
                continue
            parts.append(child.get_text(" ", strip=True))
        else:
            parts.append(str(child))
    value = _normalize_text(" ".join(parts))
    return value or _text(tag)


def _language_code(value: str | None) -> str | None:
    if not value:
        return None
    normalized = normalize_language_token(value)
    return language_alias_to_code().get(normalized, normalized) or None


def _preview_url(img: Tag | None, *, base_url: str | None = None) -> str | None:
    if img is None:
        return None
    for attr in ("data-src", "data-original", "src"):
        value = get_attr(img, attr)
        if value and not value.startswith("data:"):
            return urljoin(_site_base(base_url) + "/", value)
    return None


def _is_captcha_html(html: str, url: str = "") -> bool:
    """Detect Welib's hCaptcha page from URL, title, or hCaptcha element."""
    if hcaptcha_marker(html, url):
        return True
    if not html:
        return False
    soup = BeautifulSoup(html, "html.parser")
    title = _normalize_text(soup.title.get_text(" ", strip=True)).lower() if soup.title else ""
    return "captcha" in title or "verify you are human" in title


_PARKED_PAGE_MARKERS = (
    "domain is for sale",
    "domain for sale",
    "buy this domain",
    "domain is parked",
    "parked domain",
    "this domain is for sale",
    "domain has expired",
)


_ERROR_PAGE_MARKERS = (
    "something went wrong",
    "internal server error",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "error establishing a database connection",
    "too many requests",
)
_ERROR_PAGE_TITLES = {
    "error",
    "access denied",
    "too many requests",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "page not found",
}


def _unusable_search_page_reason(html: str) -> str | None:
    """Return why a search response is not a usable Welib page, if it is not."""
    if not html or not html.strip():
        return "empty response"
    lowered = html.lower()
    if any(marker in lowered for marker in _PARKED_PAGE_MARKERS):
        return "parked or unrelated page"
    soup = BeautifulSoup(html, "html.parser")
    title = _normalize_text(soup.title.get_text(" ", strip=True)).lower() if soup.title else ""
    if (
        title in _ERROR_PAGE_TITLES
        or title.startswith("error")
        or re.match(r"^[45]\d\d\b", title)
        or "page not found" in title
    ):
        return "error page"
    if not soup.select(".book-card") and any(marker in lowered for marker in _ERROR_PAGE_MARKERS):
        return "error page"
    return None


class _SearchCard(TypedDict):
    md5: str
    title: str
    author: str | None
    preview: str | None
    formats: list[str]
    language: str | None
    year: str | None
    size: str | None
    source_url: str


_last_configured_sessions: dict[str, str] = {}


def _request_cookies(seed_cookie: str, *, base_url: str | None = None) -> dict[str, str]:
    """Build the Welib-host cookie map from the seed and remembered session cookies."""
    cookies = {"session": seed_cookie}
    host = (urlparse(base_url or _site_base()).hostname or "").lower()
    if host:
        previous_seed = _last_configured_sessions.get(host)
        if previous_seed is not None and previous_seed != seed_cookie:
            # The user replaced WELIB_SESSION: drop the remembered session from the
            # old seed so the new value is sent instead of the stale verified cookie.
            cookie_store.clear_cf_cookies(host)
        _last_configured_sessions[host] = seed_cookie
        stored = cookie_store.get_cf_cookies_for_domain(host)
        cookies.update(
            {
                name: value
                for name, value in stored.items()
                if isinstance(name, str) and name and isinstance(value, str) and value
            }
        )
    return cookies


def _solve_captcha(
    url: str,
    request_cookies: dict[str, str],
    cancel_flag: Event | None,
    status_callback: Callable[[str, str | None], None] | None,
) -> tuple[str, str]:
    """Hand Welib's hCaptcha page to the protection bypasser and return its page."""
    if not downloader.is_cf_bypass_enabled():
        raise DirectDownloadUnavailableError(_CAPTCHA_DISABLED_MESSAGE)

    cancel = cancel_flag if cancel_flag is not None else search_deadline.cancel_event()
    try:
        html = downloader.get_bypassed_page(
            url,
            None,
            cancel,
            cookies=dict(request_cookies),
            status_callback=status_callback,
            force_internal=True,
            allow_hcaptcha_solver=True,
        )
    except _BYPASS_EXCEPTIONS as exc:
        if cancel_flag is not None and cancel_flag.is_set():
            return "", url
        if search_deadline.expired():
            msg = search_deadline.deadline_message()
            raise DirectDownloadUnavailableError(msg) from exc
        msg = f"Welib CAPTCHA bypass failed: {exc}"
        raise DirectDownloadUnavailableError(msg) from exc

    if cancel_flag is not None and cancel_flag.is_set():
        return "", url
    if not html or _is_captcha_html(html):
        raise DirectDownloadUnavailableError(_CAPTCHA_MESSAGE)
    logger.info("Welib CAPTCHA solved by the bypasser")
    return html, url


def _fetch_html(
    url: str,
    cookie: str,
    *,
    base_url: str | None = None,
    cancel_flag: Event | None = None,
    status_callback: Callable[[str, str | None], None] | None = None,
) -> tuple[str, str]:
    """Fetch a Welib page with only Welib-host cookies.

    Redirects are followed manually and only while they stay on the Welib host
    that was asked, so the cookie cannot leak to another host.  A redirect or
    page that is Welib's hCaptcha challenge is solved by the bypasser seeded with
    the current session cookie.
    """
    expected_base = base_url or mirror_for_url(url, _mirrors()) or _base_url()
    if not expected_base or not _is_welib_url(url, expected_base):
        msg = f"Refusing to fetch a non-Welib URL: {url}"
        raise DirectDownloadUnavailableError(msg)

    session = network.get_public_session()
    request_cookies = _request_cookies(cookie, base_url=expected_base)
    current_url = url
    for _ in range(_MAX_REDIRECTS + 1):
        if cancel_flag is not None and cancel_flag.is_set():
            return "", current_url

        response = session.get(
            current_url,
            headers=_html_headers(current_url),
            cookies=request_cookies,
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        response_cookies = getattr(response, "cookies", None)
        rotated_session = response_cookies.get("session") if response_cookies else None
        if isinstance(rotated_session, str) and rotated_session:
            request_cookies["session"] = rotated_session

        status_code = getattr(response, "status_code", 0)
        if status_code in _REDIRECT_STATUSES:
            headers = getattr(response, "headers", {}) or {}
            location = headers.get("Location") or headers.get("location")
            if location:
                next_url = urljoin(current_url, location)
                if not _is_welib_url(next_url, expected_base):
                    msg = f"Welib redirected off its configured host: {next_url}"
                    raise DirectDownloadUnavailableError(msg)
                if _is_captcha_html("", next_url):
                    return _solve_captcha(url, request_cookies, cancel_flag, status_callback)
                current_url = next_url
                continue

        text = getattr(response, "text", "") or ""
        final_url = getattr(response, "url", "") or current_url
        if _is_captcha_html(text, final_url):
            return _solve_captcha(url, request_cookies, cancel_flag, status_callback)

        if status_code >= 400:
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()

        return text, final_url

    msg = "Welib redirected too many times"
    raise requests.exceptions.TooManyRedirects(msg)


def _extract_search_record(
    card: Tag,
    *,
    base_url: str | None = None,
) -> _SearchCard | None:
    """Extract one search card into provider-neutral fields."""
    links = card.select('a[href*="/md5/"]')
    md5: str | None = None
    for link in links:
        href = get_attr(link, "href") or ""
        match = _MD5_PAGE_RE.search(urlparse(href).path)
        if match:
            md5 = match.group(1).lower()
            break
    if not md5:
        return None

    title_tag = card.select_one('a[href*="/md5/"] h2') or card.select_one("h2")
    title = _text(title_tag)
    if not title:
        return None

    author_tag = card.select_one('a[href^="/search?q="]')
    author = _text(author_tag)
    if not author:
        data_img = card.select_one("img[data-author]")
        if data_img is not None:
            author = _normalize_text(get_attr(data_img, "data-author") or "") or None

    img = card.select_one("img")
    preview = _preview_url(img, base_url=base_url)

    formats: list[str] = []
    language: str | None = None
    year: str | None = None
    size: str | None = None

    meta_div = card.select_one("div.mb-1.overflow-x-auto")
    if meta_div is not None:
        meta_spans = meta_div.find_all("span", recursive=False)
        for index, span in enumerate(meta_spans):
            span_text = _normalize_text(span.get_text(" ", strip=True))
            if not span_text:
                continue
            classes = span.get("class") or []
            if "uppercase" in classes or index == 0:
                for part in _FORMATS_SPLIT_RE.split(span_text.lstrip("· ").strip()):
                    token = part.strip().lower()
                    if token and token not in formats:
                        formats.append(token)
                continue
            chip = span_text.lstrip("· ").strip()
            if _YEAR_CHIP_RE.fullmatch(chip):
                year = year or chip
            elif _SIZE_CHIP_RE.fullmatch(chip):
                size = size or normalize_size(chip)
            elif not language and re.fullmatch(r"[A-Za-z][A-Za-z ,'-]{1,40}", chip):
                language = chip

    if not formats:
        formats = [""]

    return {
        "md5": md5,
        "title": title,
        "author": author,
        "preview": preview,
        "formats": formats,
        "language": language,
        "year": year,
        "size": size,
        "source_url": _book_url(md5, base_url),
    }


def parse_search_results(
    html: str,
    filters: SearchFilters | None,
    *,
    base_url: str | None = None,
) -> list[BrowseRecord]:
    """Parse a Welib search page into records with ``welib:<md5>`` IDs."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select(".book-list .book-card")
    if not cards:
        cards = soup.select(".book-card")

    requested_languages = (
        normalize_requested_languages(filters.lang) if filters and filters.lang else set()
    )
    requested_formats = (
        {value.casefold() for value in (filters.format or get_supported_formats())}
        if filters
        else set()
    )

    records: list[BrowseRecord] = []
    for card in cards:
        parsed = _extract_search_record(card, base_url=base_url)
        if parsed is None:
            continue

        language = _language_code(parsed["language"])
        if not book_matches_requested_languages(language, requested_languages):
            continue

        for raw_format in parsed["formats"]:
            book_format = raw_format.casefold()
            if book_format and requested_formats and book_format not in requested_formats:
                continue
            records.append(
                BrowseRecord(
                    id=f"{PROVIDER_ID}:{parsed['md5']}",
                    title=parsed["title"],
                    source="direct_download",
                    author=parsed["author"],
                    year=parsed["year"],
                    language=language,
                    format=book_format or None,
                    size=parsed["size"],
                    preview=parsed["preview"],
                    source_url=parsed["source_url"],
                )
            )
    return records


def _row_value(row: Tag) -> tuple[str, str | None]:
    """Return the label and value text from one book metadata row.

    The captured page uses ``span.text-gray-500`` for the label and a sibling
    node for the value.  Publisher uses a malformed ``<san>`` tag in the capture,
    so read the second direct child rather than looking only for a span.
    """
    label_tag = row.select_one("span.text-gray-500") or row.find("span")
    label = (
        _normalize_text(label_tag.get_text(" ", strip=True)).rstrip(":").lower()
        if label_tag
        else ""
    )
    children = row.find_all(recursive=False)
    value: str | None = None
    if len(children) >= 2:
        value = _text(children[1])
    elif label_tag is not None:
        sibling = label_tag.find_next_sibling()
        if isinstance(sibling, Tag):
            value = _text(sibling)
    return label, value


def parse_book_page(
    html: str,
    md5: str,
    *,
    base_url: str | None = None,
) -> BrowseRecord:
    """Parse a Welib ``/md5/<md5>`` page into a browse record."""
    normalized_md5 = _normalize_md5(md5)
    if not normalized_md5:
        msg = f"Invalid Welib MD5: {md5!r}"
        raise ValueError(msg)

    soup = BeautifulSoup(html, "html.parser")
    title_tag = soup.select_one("main div.flex.flex-col.mb-4 > h1") or soup.select_one("main h1")
    if title_tag is None:
        title_tag = soup.find("h1")
    title = _title_text(title_tag)
    if not title:
        msg = f"Failed to parse Welib book page for MD5: {normalized_md5}"
        raise RuntimeError(msg)

    author: str | None = None
    title_block = title_tag.parent if isinstance(title_tag, Tag) else None
    if isinstance(title_block, Tag):
        # The direct child anchor is the author.  The anchor inside h1 is only
        # a search icon, and breadcrumb links sit outside this block.
        for anchor in title_block.find_all("a", href=True, recursive=False):
            href = get_attr(anchor, "href") or ""
            if href.startswith("/search?q="):
                author = _text(anchor)
                if author:
                    break
        if not author:
            for anchor in title_block.select('a[href^="/search?q="]'):
                candidate = _text(anchor)
                if candidate:
                    author = candidate
                    break

    language: str | None = None
    book_format: str | None = None
    size: str | None = None
    publisher: str | None = None
    year: str | None = None

    for grid in soup.select("main div.grid.grid-cols-1") or soup.select("div.grid.grid-cols-1"):
        for row in grid.select("div.flex.justify-between.py-2.border-b"):
            label, value = _row_value(row)
            if not label:
                continue
            if label == "language" and value:
                language = _language_code(value)
            elif label == "filetype" and value:
                format_part, separator, size_part = value.partition(",")
                book_format = format_part.strip().lower() or None
                if separator and size_part.strip():
                    size = normalize_size(size_part.strip())
            elif label == "publisher" and value:
                publisher = value
            elif label in ("year published", "year") and value:
                year = value

    if not book_format:
        # Fallback from the page title: "The Hobbit ( PDF, 1.1 MB ) - WeLib".
        title_text = _text(soup.title) or ""
        match = re.search(r"\(([^,)]+),\s*([^)]+)\)\s*-\s*WeLib", title_text, re.IGNORECASE)
        if match:
            book_format = match.group(1).strip().lower() or None
            size = size or normalize_size(match.group(2).strip())

    preview = None
    og_image = soup.find("meta", attrs={"property": "og:image"})
    if isinstance(og_image, Tag):
        content = get_attr(og_image, "content")
        if content and not content.startswith("data:"):
            preview = urljoin(_site_base(base_url) + "/", content)
    if preview is None:
        preview = _preview_url(soup.select_one("main img"), base_url=base_url)

    return BrowseRecord(
        id=f"{PROVIDER_ID}:{normalized_md5}",
        title=title,
        source="direct_download",
        author=author,
        publisher=publisher,
        year=year,
        language=language,
        format=book_format,
        size=size,
        preview=preview,
        source_url=_book_url(normalized_md5, base_url),
    )


def find_slow_download_url(
    page: str | BeautifulSoup | Tag,
    md5: str,
    book_format: str | None = None,
    *,
    base_url: str | None = None,
) -> str | None:
    """Return the book page's slow-download URL for ``md5`` and ``book_format``."""
    normalized_md5 = _normalize_md5(md5)
    if not normalized_md5:
        return None

    soup = BeautifulSoup(page, "html.parser") if isinstance(page, str) else page
    panel = soup.find(id="md5-panel-downloads")
    scope = panel if isinstance(panel, Tag) else soup
    slow_block = scope.select_one("div.mt-8.mb-4.rounded-md")
    if isinstance(slow_block, Tag):
        scope = slow_block

    requested_format = (
        book_format.strip().lower()
        if isinstance(book_format, str) and book_format.strip()
        else None
    )
    base = _site_base(base_url)

    for anchor in scope.select('a[href*="/slow_download/"]'):
        href = get_attr(anchor, "href") or ""
        if not href:
            continue
        try:
            match = _SLOW_PAGE_RE.search(urlparse(href).path)
        except ValueError:
            continue
        if not match or match.group(1).lower() != normalized_md5:
            continue

        row = anchor.find_parent("li")
        row_format: str | None = None
        if isinstance(row, Tag):
            format_tag = row.find("strong")
            if isinstance(format_tag, Tag):
                row_format = (
                    _normalize_text(format_tag.get_text(" ", strip=True))
                    .rstrip(":")
                    .strip()
                    .lower()
                    or None
                )
        if requested_format and row_format and row_format != requested_format:
            continue

        slow_url = urljoin(base + "/", href)
        if not _is_welib_url(slow_url, base):
            logger.warning("Ignoring Welib slow link that is not on the Welib host: %s", slow_url)
            continue
        return slow_url

    return None


def _extract_countdown_seconds(soup: BeautifulSoup, html: str) -> int:
    match = _COUNTDOWN_SCRIPT_RE.search(html)
    if match:
        return min(int(match.group(1)), _COUNTDOWN_MAX_SECONDS)
    countdown = soup.select_one(".js-partner-countdown")
    if isinstance(countdown, Tag):
        text = countdown.get_text(" ", strip=True)
        clock = re.search(r"(\d+)\s*:\s*(\d{2})", text)
        if clock:
            seconds = int(clock.group(1)) * 60 + int(clock.group(2))
            return min(seconds, _COUNTDOWN_MAX_SECONDS)
        digits = re.search(r"\d+", text)
        if digits:
            return min(int(digits.group(0)), _COUNTDOWN_MAX_SECONDS)
    return 30


def _wait_for_countdown(
    seconds: int,
    cancel_flag: Event | None,
    status_callback: Callable[[str, str | None], None] | None,
) -> bool:
    wait_seconds = max(0, min(int(seconds), _COUNTDOWN_MAX_SECONDS))
    if wait_seconds == 0:
        return not (cancel_flag is not None and cancel_flag.is_set())
    total_wait = wait_seconds + _COUNTDOWN_MARGIN_SECONDS
    for remaining in range(total_wait, 0, -1):
        if cancel_flag is not None and cancel_flag.is_set():
            logger.info("Welib countdown cancelled")
            return False
        if status_callback:
            status_callback("resolving", f"Welib - Waiting {remaining}s")
        time.sleep(1)
    return True


def _ready_download_url(
    soup: BeautifulSoup,
    md5: str,
    *,
    slow_url: str,
    book_format: str | None = None,
) -> str | None:
    """Pick and validate the single ready-page partner download link."""
    normalized_md5 = md5.lower()
    requested_format = (
        book_format.strip().lower()
        if isinstance(book_format, str) and book_format.strip()
        else None
    )
    candidates = soup.select("a.js-partner-download-link[href]")
    if not candidates:
        logger.warning("Welib slow page has no partner download link")
        return None

    for anchor in candidates:
        href = get_attr(anchor, "href") or ""
        if not href:
            continue
        absolute = urljoin(slow_url, href)
        try:
            parsed = urlparse(absolute)
        except ValueError:
            continue
        if parsed.scheme != "https":
            logger.warning("Welib partner download link is not HTTPS: %s", absolute)
            continue
        lowered_path = parsed.path.lower()
        if "/fast_download/" in lowered_path or "/auto_download/" in lowered_path:
            logger.warning("Welib partner link uses a forbidden download path: %s", absolute)
            continue
        decoded = unquote(absolute).lower()
        if normalized_md5 not in decoded:
            logger.warning("Welib partner link does not contain the requested MD5; ignoring it")
            continue
        link_text = _normalize_text(anchor.get_text(" ", strip=True))
        text_format_match = _DOWNLOAD_LINK_TEXT_RE.search(link_text)
        if (
            requested_format
            and text_format_match
            and text_format_match.group(1).lower() != requested_format
        ):
            logger.warning(
                "Welib partner link format %r does not match requested %r",
                text_format_match.group(1),
                requested_format,
            )
            continue
        return absolute

    logger.warning("Welib partner link did not match the requested MD5 and format")
    return None


class WelibProvider:
    """Welib provider: searches Welib and downloads through its slow page."""

    id = PROVIDER_ID
    display_name = DEFAULT_DISPLAY_NAME

    def __init__(self) -> None:
        self._last_search_type = "title_author"
        self._total_results: int | str | None = None

    @property
    def last_search_type(self) -> str:
        return self._last_search_type

    @property
    def total_results(self) -> int | str | None:
        return self._total_results

    def is_enabled(self) -> bool:
        return _base_url() is not None and _session_cookie_value() is not None and _is_switched_on()

    def handles(self, url: str) -> bool:
        return _is_welib_url(url)

    def _ensure_configured(self) -> tuple[str, str]:
        base_url = _base_url()
        cookie = _session_cookie_value()
        if not base_url or not cookie:
            msg = (
                "Welib is not configured. Add a Welib mirror URL in Mirrors and set "
                "WELIB_SESSION in Download Sources."
            )
            raise DirectDownloadUnavailableError(msg)
        return base_url, cookie

    def _queries(
        self,
        plan: ReleaseSearchPlan,
        *,
        expand_search: bool,
    ) -> list[tuple[str, str]]:
        """Return ``(query, search_type)`` pairs in search order."""
        manual_query = getattr(plan, "manual_query", None)
        if isinstance(manual_query, str) and manual_query.strip():
            return [(manual_query.strip(), "manual")]

        queries: list[tuple[str, str]] = []
        if not expand_search:
            isbn_candidates = getattr(plan, "isbn_candidates", None) or []
            if isbn_candidates:
                isbn = str(isbn_candidates[0]).strip()
                if isbn:
                    queries.append((isbn, "isbn"))

        author = str(getattr(plan, "author", "") or "").strip()
        variants = (
            getattr(plan, "grouped_title_variants", None)
            or getattr(plan, "title_variants", None)
            or []
        )
        seen: set[str] = set()
        for variant in variants:
            title = str(getattr(variant, "title", "") or "").strip()
            if not title:
                continue
            for candidate, kind in (
                (f"{title} {author}".strip(), "title_author"),
                (title, "title_author"),
            ):
                if candidate and candidate not in seen:
                    seen.add(candidate)
                    queries.append((candidate, kind))
        if not queries:
            primary = str(getattr(plan, "primary_query", "") or "").strip()
            if primary:
                queries.append((primary, "title_author"))
        return queries

    def search(
        self,
        book: BookMetadata,
        plan: ReleaseSearchPlan,
        *,
        expand_search: bool = False,
        content_type: str = "ebook",
    ) -> list[BrowseRecord]:
        """Search Welib with ISBN first, then title and author queries.

        Mirrors are tried in order, with the mirror that answered last time first.
        A mirror that cannot be reached, returns a CAPTCHA page or serves an unusable
        page is skipped. When every mirror fails, the error names each one and why.
        """
        del book, content_type
        mirrors = _mirrors()
        cookie = _session_cookie_value()
        if not mirrors or not cookie:
            return []

        self._last_search_type = "title_author"
        self._total_results = None

        if plan.source_filters is not None:
            filters = plan.source_filters
            languages = getattr(plan, "languages", None)
            if languages is not None:
                filters = replace(filters, lang=languages)
        else:
            filters = SearchFilters(lang=getattr(plan, "languages", None))
        queries = self._queries(plan, expand_search=expand_search)

        failures: list[tuple[str, str]] = []
        for base_url in ordered_mirrors(PROVIDER_ID, mirrors):
            mirror_failed = False
            for query, search_type in queries:
                if not query:
                    continue
                if search_deadline.expired():
                    logger.info("Release search budget spent; skipping remaining Welib queries")
                    raise DirectDownloadUnavailableError(search_deadline.deadline_message())
                search_url = f"{base_url}/search?q={quote_plus(query)}"
                logger.debug("Searching Welib on %s: %s", base_url, query)
                try:
                    html, final_url = _fetch_html(search_url, cookie, base_url=base_url)
                except DirectDownloadUnavailableError as exc:
                    if search_deadline.expired():
                        raise DirectDownloadUnavailableError(
                            search_deadline.deadline_message()
                        ) from exc
                    failures.append((base_url, str(exc)))
                    mirror_failed = True
                    break
                except requests.exceptions.RequestException as exc:
                    failures.append((base_url, f"Unable to reach Welib. {exc}"))
                    mirror_failed = True
                    break

                if _is_captcha_html(html, final_url):
                    failures.append((base_url, _CAPTCHA_MESSAGE))
                    mirror_failed = True
                    break
                unusable_reason = _unusable_search_page_reason(html)
                if unusable_reason is not None:
                    failures.append((base_url, unusable_reason))
                    mirror_failed = True
                    break

                records = parse_search_results(html, filters, base_url=base_url)
                if records:
                    mark_working_mirror(PROVIDER_ID, base_url)
                    self._last_search_type = search_type
                    logger.info(
                        "Found %s Welib releases for %r on %s", len(records), query, base_url
                    )
                    return records

            if not mirror_failed:
                mark_working_mirror(PROVIDER_ID, base_url)
                return []

        forget_working_mirror(PROVIDER_ID)
        if failures:
            detail = describe_mirror_failures(failures)
            msg = f"Unable to search Welib on any configured mirror. {detail}"
            raise DirectDownloadUnavailableError(msg)
        return []

    def get_record(
        self,
        record_id: str,
        *,
        fetch_download_count: bool = True,
    ) -> BrowseRecord | None:
        """Reopen one Welib record from its MD5 or ``welib:<md5>`` ID."""
        del fetch_download_count
        md5 = _normalize_md5(record_id)
        if not md5:
            return None
        _, cookie = self._ensure_configured()

        failures: list[tuple[str, str]] = []
        for base_url in ordered_mirrors(PROVIDER_ID, _mirrors()):
            book_url = _book_url(md5, base_url)
            try:
                html, final_url = _fetch_html(book_url, cookie, base_url=base_url)
            except DirectDownloadUnavailableError as exc:
                if search_deadline.expired():
                    raise DirectDownloadUnavailableError(
                        search_deadline.deadline_message()
                    ) from exc
                failures.append((base_url, str(exc)))
                continue
            except requests.exceptions.RequestException as exc:
                failures.append((base_url, f"Unable to reach Welib. {exc}"))
                continue
            if _is_captcha_html(html, final_url):
                failures.append((base_url, _CAPTCHA_MESSAGE))
                continue
            if not html:
                failures.append((base_url, "empty response"))
                continue
            try:
                record = parse_book_page(html, md5, base_url=base_url)
            except (RuntimeError, ValueError) as exc:
                failures.append((base_url, str(exc)))
                continue
            mark_working_mirror(PROVIDER_ID, base_url)
            return record

        forget_working_mirror(PROVIDER_ID)
        detail = describe_mirror_failures(failures)
        msg = f"Unable to reach Welib for record {md5}. {detail}"
        raise DirectDownloadUnavailableError(msg)

    def _resolve_cdn_url(
        self,
        slow_url: str,
        md5: str,
        book_info_format: str | None,
        cookie: str,
        cancel_flag: Event | None,
        status_callback: Callable[[str, str | None], None] | None,
    ) -> tuple[str | None, str]:
        """Follow the slow page through its countdown and return the CDN URL."""
        current_url = slow_url
        for round_index in range(_MAX_COUNTDOWN_ROUNDS + 1):
            status_text = (
                "Fetching Welib slow download page"
                if round_index == 0
                else "Fetching Welib download link"
            )
            if status_callback:
                status_callback("resolving", status_text)

            html, final_url = _fetch_html(
                current_url,
                cookie,
                cancel_flag=cancel_flag,
                status_callback=status_callback,
            )
            if cancel_flag is not None and cancel_flag.is_set():
                return None, current_url
            if not html:
                logger.warning("Welib slow download page could not be fetched: %s", current_url)
                return None, current_url
            if _is_captcha_html(html, final_url):
                logger.warning("Welib slow download page returned a CAPTCHA page")
                return None, current_url

            soup = BeautifulSoup(html, "html.parser")
            if soup.select_one(".js-partner-countdown") is not None:
                if round_index >= _MAX_COUNTDOWN_ROUNDS:
                    logger.warning(
                        "Welib countdown did not finish after %s rounds", round_index + 1
                    )
                    return None, current_url
                seconds = _extract_countdown_seconds(soup, html)
                if not _wait_for_countdown(seconds, cancel_flag, status_callback):
                    return None, current_url
                continue

            cdn_url = _ready_download_url(
                soup,
                md5,
                slow_url=final_url or current_url,
                book_format=book_info_format,
            )
            return cdn_url, final_url or current_url

        return None, current_url

    def download(
        self,
        book_info: BrowseRecord,
        book_path: Path,
        progress_callback: Callable[[float], None] | None,
        cancel_flag: Event | None,
        status_callback: Callable[[str, str | None], None] | None,
    ) -> str | None:
        """Download one Welib record, using the member API first when configured."""
        base_url, cookie = self._ensure_configured()
        if not self.is_enabled():
            msg = "Welib is not enabled"
            raise RuntimeError(msg)

        md5 = _normalize_md5(book_info.id) or _md5_from_url(book_info.source_url)
        if not md5:
            msg = f"Welib record {book_info.id!r} has no valid MD5"
            raise RuntimeError(msg)

        source_base = (
            mirror_for_url(book_info.source_url, _mirrors()) if book_info.source_url else None
        )
        if book_info.source_url and source_base is None:
            msg = f"Welib record {book_info.id!r} does not point at a configured mirror"
            raise RuntimeError(msg)
        if source_base:
            base_url = source_base

        book_url = _book_url(md5, base_url)
        if book_info.source_url and _md5_from_url(book_info.source_url) == md5:
            book_url = book_info.source_url

        def status(message: str) -> None:
            if status_callback:
                status_callback("resolving", message)

        def download_cdn(cdn_url: str, referer: str) -> str | None:
            if cancel_flag is not None and cancel_flag.is_set():
                return None
            status("Downloading from Welib")
            data = downloader.download_url(
                cdn_url,
                book_info.size or "",
                progress_callback,
                cancel_flag,
                None,
                status_callback,
                referer=referer,
                use_cf_cookies=False,
            )
            if not data:
                logger.warning("No data received from Welib CDN for %s", book_info.title)
                return None
            if cancel_flag is not None and cancel_flag.is_set():
                return None
            data.seek(0)
            payload = data.read()
            head = payload[:64].lstrip().lower()
            if not payload or head.startswith((b"<!doctype", b"<html")):
                logger.warning("Welib CDN returned an HTML page or an empty body")
                return None
            with book_path.open("wb") as output:
                output.write(payload)
            return cdn_url

        result: str | None = None
        try:
            secret_key = _secret_key_value()
            if secret_key:
                fast_url = _fetch_fast_download_url(
                    base_url,
                    md5,
                    secret_key,
                    cancel_flag=cancel_flag,
                    status_callback=status_callback,
                )
                if fast_url:
                    result = download_cdn(fast_url, book_url)
                    if result:
                        logger.info("Resolved Welib fast CDN URL for %s", book_info.title)
                        return result
                    if cancel_flag is not None and cancel_flag.is_set():
                        return None
                    logger.warning(
                        "Welib fast download failed for %s; falling back to the slow page",
                        book_info.title,
                    )

            status("Fetching Welib book page")
            html, final_url = _fetch_html(
                book_url,
                cookie,
                base_url=base_url,
                cancel_flag=cancel_flag,
                status_callback=status_callback,
            )
            if cancel_flag is not None and cancel_flag.is_set():
                return None
            if not html:
                logger.warning("Welib book page could not be fetched: %s", book_url)
                return None
            if _is_captcha_html(html, final_url):
                logger.warning("Welib book page returned a CAPTCHA page")
                return None

            slow_url = find_slow_download_url(
                html,
                md5,
                book_format=book_info.format,
                base_url=base_url,
            )
            if not slow_url:
                logger.warning(
                    "No Welib slow download link for MD5 %s and format %r",
                    md5,
                    book_info.format,
                )
                return None

            cdn_url, slow_page_url = self._resolve_cdn_url(
                slow_url,
                md5,
                book_info.format,
                cookie,
                cancel_flag,
                status_callback,
            )
            if not cdn_url:
                logger.warning("Welib did not return a valid CDN link for MD5 %s", md5)
                return None
            result = download_cdn(cdn_url, slow_page_url or slow_url)
        except DirectDownloadUnavailableError as exc:
            logger.warning("Welib download failed for %s: %s", book_info.title, exc)
            raise
        except requests.exceptions.RequestException as exc:
            msg = f"Unable to reach Welib. {exc}"
            logger.warning("Welib download failed for %s: %s", book_info.title, msg)
            raise DirectDownloadUnavailableError(msg) from exc
        except (OSError, ValueError) as exc:
            logger.warning("Welib download failed for %s: %s", book_info.title, exc)
            return None
        else:
            if result:
                logger.info("Resolved Welib CDN URL for %s", book_info.title)
            return result
