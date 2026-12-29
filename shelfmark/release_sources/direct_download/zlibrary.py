"""Z-Library search and download through its app API (EAPI).

Z-Library's Android API returns JSON under ``/eapi``. Search and download-link
resolution need the ``remix_userid`` and ``remix_userkey`` cookies copied from
a signed-in browser session (``ZLIB_SESSION``). The session is sent only to the
configured Z-Library mirrors. Download links returned by the API are signed CDN
URLs and are fetched without the account cookies.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from html import unescape
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import requests

from shelfmark.core import search_deadline
from shelfmark.core.config import config
from shelfmark.core.languages import language_name
from shelfmark.core.logger import setup_logger
from shelfmark.core.models import SearchFilters
from shelfmark.core.zlib_session import parse_zlib_session
from shelfmark.download import http as downloader
from shelfmark.download import network
from shelfmark.release_sources import BrowseRecord
from shelfmark.release_sources.direct_download.common import (
    MIN_VALID_FILE_SIZE,
    DirectDownloadUnavailableError,
    book_matches_requested_languages,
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

PROVIDER_ID = "zlib"
DISPLAY_NAME = "Z-Library"
_DEFAULT_LIMIT = 50
_REQUEST_TIMEOUT = (10, 30)
_HTML_SIGNATURES = (b"<!doctype", b"<html")
_HASH_RE = re.compile(r"^[A-Za-z0-9]+$")
_AUTH_ERROR_RE = re.compile(
    r"unauthori[sz]ed|please log.?in|invalid credentials|access denied|"
    r"sign.?in|authentication|session (?:expired|invalid)",
    re.IGNORECASE,
)
_QUOTA_ERROR_RE = re.compile(
    r"download(?:s)? (?:limit|quota)|daily limit|limit reached|quota|"
    r"too many downloads|allowance",
    re.IGNORECASE,
)
_SESSION_REJECTED_MESSAGE = (
    "Z-Library rejected the session. Check the remix_userid and remix_userkey "
    "cookies in ZLIB_SESSION."
)
_DOWNLOAD_LIMIT_MESSAGE = "Z-Library download limit reached for this account."


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = unescape(str(value))
    return " ".join(text.split())


def _optional_text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = _clean_text(value)
    return text or None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _session() -> tuple[str, str] | None:
    return parse_zlib_session(config.get("ZLIB_SESSION", ""))


def _mirrors() -> list[str]:
    from shelfmark.core import mirrors

    return normalize_mirrors(mirrors.get_zlib_mirrors())


def _base_url() -> str | None:
    bases = _mirrors()
    return bases[0] if bases else None


def _is_switched_on() -> bool:
    entries = config.get("SOURCE_PRIORITY")
    if not isinstance(entries, list):
        return True
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id") == PROVIDER_ID:
            return bool(entry.get("enabled", True))
    return False


def _cookie_dict(session: tuple[str, str]) -> dict[str, str]:
    user_id, user_key = session
    return {"remix_userid": user_id, "remix_userkey": user_key}


def _api_headers(*, post: bool = False) -> dict[str, str]:
    headers = {
        "User-Agent": downloader.DOWNLOAD_HEADERS["User-Agent"],
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": downloader.DOWNLOAD_HEADERS["Accept-Language"],
        "source": "shelfmark",
    }
    if post:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    return headers


def _auth_headers(session: tuple[str, str], *, post: bool = False) -> dict[str, str]:
    headers = _api_headers(post=post)
    user_id, user_key = session
    headers["remix-userid"] = user_id
    headers["remix-userkey"] = user_key
    return headers


def _payload_error(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    error: object = payload.get("error")
    if not error:
        error = payload.get("message")
    if isinstance(error, dict):
        error = error.get("message") or error.get("error")
    return _clean_text(error)[:300]


def _ensure_success(payload: dict[str, Any], *, action: str) -> None:
    success = payload.get("success")
    if success == 1 or success is True or str(success) == "1":
        return
    error_text = _payload_error(payload)
    if error_text and _AUTH_ERROR_RE.search(error_text):
        raise DirectDownloadUnavailableError(_SESSION_REJECTED_MESSAGE)
    if error_text and _QUOTA_ERROR_RE.search(error_text):
        raise DirectDownloadUnavailableError(_DOWNLOAD_LIMIT_MESSAGE)
    detail = f": {error_text}" if error_text else ""
    msg = f"Z-Library {action} failed{detail}"
    raise DirectDownloadUnavailableError(msg)


def _rate_limit_label(action: str) -> str:
    if action == "search":
        return "search requests"
    if action == "download link":
        return "download requests"
    return "requests"


def _decode_json_response(response: object, *, action: str) -> dict[str, Any]:
    raw_status = getattr(response, "status_code", 0)
    status_code = raw_status if isinstance(raw_status, int) else 0
    raw_text = getattr(response, "text", "")
    text = raw_text if isinstance(raw_text, str) else ""

    payload: object = None
    if text:
        try:
            payload = json.loads(text)
        except TypeError, ValueError:
            payload = None
    error_text = _payload_error(payload)

    if status_code in (301, 302, 303, 307, 308):
        msg = f"Z-Library redirected ({status_code}). Add the final mirror URL, not a redirector."
        raise DirectDownloadUnavailableError(msg)
    if status_code == 429:
        label = _rate_limit_label(action)
        msg = f"Z-Library is limiting {label} right now (HTTP 429). Try again later."
        raise DirectDownloadUnavailableError(msg)
    if status_code >= 400:
        if status_code in (401, 403) or _AUTH_ERROR_RE.search(error_text):
            raise DirectDownloadUnavailableError(_SESSION_REJECTED_MESSAGE)
        if error_text and _QUOTA_ERROR_RE.search(error_text):
            raise DirectDownloadUnavailableError(_DOWNLOAD_LIMIT_MESSAGE)
        if "<html" in text[:1000].lower():
            msg = (
                f"Z-Library returned a web page instead of JSON (HTTP {status_code}). "
                "Try another mirror."
            )
            raise DirectDownloadUnavailableError(msg)
        detail = f": {error_text}" if error_text else ""
        msg = f"Z-Library {action} failed (HTTP {status_code}){detail}"
        raise DirectDownloadUnavailableError(msg)
    if not isinstance(payload, dict):
        if "<html" in text[:1000].lower():
            msg = "Z-Library returned a web page instead of JSON. Try another mirror."
            raise DirectDownloadUnavailableError(msg)
        msg = f"Z-Library {action} returned an invalid response."
        raise DirectDownloadUnavailableError(msg)

    _ensure_success(payload, action=action)
    return payload


def _book_size(book: dict[str, Any]) -> str | None:
    raw = book.get("filesizeString")
    if isinstance(raw, str) and raw.strip():
        return normalize_size(raw.strip())
    filesize = book.get("filesize")
    if isinstance(filesize, bool) or not isinstance(filesize, (int, float)) or filesize <= 0:
        return None
    size = float(filesize)
    if size < 1024:
        return f"{size:.0f} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return None


def _book_page_url(book: dict[str, Any], base_url: str) -> str | None:
    for key in ("href", "url"):
        raw = book.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = urljoin(base_url.rstrip("/") + "/", raw.strip())
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        if parsed.username or parsed.password:
            continue
        if url_matches_base(candidate, base_url):
            return candidate
    return None


def _cover_url(book: dict[str, Any]) -> str | None:
    raw = book.get("cover")
    if not isinstance(raw, str):
        return None
    candidate = unescape(raw.strip())
    if not candidate:
        return None
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return candidate


def _language_code(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = normalize_language_token(value)
    return language_alias_to_code().get(normalized, normalized) or None


def _parse_record_ref(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate.lower().startswith(f"{PROVIDER_ID}:"):
        candidate = candidate.split(":", 1)[1].strip()
    book_id, separator, book_hash = candidate.partition(":")
    book_id = book_id.strip()
    book_hash = book_hash.strip()
    if not separator or not book_id.isdigit() or not _HASH_RE.fullmatch(book_hash):
        return None
    return book_id, book_hash


def _is_deleted(book: dict[str, Any]) -> bool:
    deleted = book.get("deleted")
    return (
        deleted is True
        or deleted == 1
        or (isinstance(deleted, str) and deleted.strip().lower() in ("1", "true"))
    )


def _record_from_book(
    book: dict[str, Any],
    *,
    base_url: str,
    requested_languages: set[str],
    requested_formats: set[str],
) -> BrowseRecord | None:
    if _is_deleted(book):
        return None
    book_id = _optional_text(book.get("id"))
    book_hash = _optional_text(book.get("hash"))
    if not book_id or not book_id.isdigit() or not book_hash or not _HASH_RE.fullmatch(book_hash):
        return None
    title = _clean_text(book.get("title"))
    if not title:
        return None
    book_format = _optional_text(book.get("extension"))
    normalized_format = book_format.lower() if book_format else ""
    if normalized_format and requested_formats and normalized_format not in requested_formats:
        return None
    language = _language_code(book.get("language"))
    if not book_matches_requested_languages(language, requested_languages):
        return None
    return BrowseRecord(
        id=f"{PROVIDER_ID}:{book_id}:{book_hash}",
        title=title,
        source="direct_download",
        author=_optional_text(book.get("author")),
        publisher=_optional_text(book.get("publisher")),
        year=_optional_text(book.get("year")),
        language=language,
        format=normalized_format or None,
        size=_book_size(book),
        preview=_cover_url(book),
        description=_optional_text(book.get("description")),
        source_url=_book_page_url(book, base_url),
    )


def _requested_languages(filters: SearchFilters) -> list[str]:
    names: list[str] = []
    for raw in filters.lang or []:
        if not isinstance(raw, str):
            continue
        token = raw.strip()
        if not token or token.lower() == "all":
            continue
        normalized = normalize_language_token(token)
        code = language_alias_to_code().get(normalized, normalized)
        name = language_name(code) or token
        lowered = name.strip().lower()
        if lowered and lowered not in names:
            names.append(lowered)
    return names


def _requested_formats(filters: SearchFilters) -> list[str]:
    formats: list[str] = []
    for raw in filters.format or get_supported_formats():
        if not isinstance(raw, str):
            continue
        token = raw.strip().lower()
        if token and token not in formats:
            formats.append(token)
    return formats


def _search_fields(query: str, filters: SearchFilters) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = [
        ("message", query),
        ("page", "1"),
        ("limit", str(_DEFAULT_LIMIT)),
        ("order", "relevance"),
    ]
    fields.extend(("languages[]", value) for value in _requested_languages(filters))
    fields.extend(("extensions[]", value) for value in _requested_formats(filters))
    return fields


def _search_total(payload: dict[str, Any]) -> int | None:
    pagination = payload.get("pagination")
    if isinstance(pagination, dict):
        total = _as_int(pagination.get("total_items"))
        if total is not None:
            return total
    return _as_int(payload.get("exactBooksCount"))


def parse_search_payload(
    payload: dict[str, Any], filters: SearchFilters, *, base_url: str
) -> tuple[list[BrowseRecord], int | None]:
    """Parse an EAPI search payload into records and the total result count."""
    raw_books = payload.get("books")
    if not isinstance(raw_books, list) or not raw_books:
        exact = payload.get("exactMatch")
        if isinstance(exact, dict) and isinstance(exact.get("books"), list):
            raw_books = exact["books"]
    if not isinstance(raw_books, list):
        msg = "Z-Library returned an unexpected search response."
        raise DirectDownloadUnavailableError(msg)

    requested_languages = normalize_requested_languages(filters.lang)
    requested_formats = {value.casefold() for value in (filters.format or get_supported_formats())}
    records: list[BrowseRecord] = []
    seen: set[str] = set()
    for raw_book in raw_books:
        if not isinstance(raw_book, dict):
            continue
        record = _record_from_book(
            raw_book,
            base_url=base_url,
            requested_languages=requested_languages,
            requested_formats=requested_formats,
        )
        if record is None or record.id in seen:
            continue
        seen.add(record.id)
        records.append(record)
    return records, _search_total(payload)


def _search_page(
    base_url: str, query: str, filters: SearchFilters, session: tuple[str, str]
) -> tuple[list[BrowseRecord], int | None]:
    url = f"{base_url}/eapi/book/search"
    response = network.get_public_session().post(
        url,
        data=_search_fields(query, filters),
        headers=_auth_headers(session, post=True),
        cookies=_cookie_dict(session),
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    payload = _decode_json_response(response, action="search")
    return parse_search_payload(payload, filters, base_url=base_url)


def _first_text(values: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = values.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _resolve_download_link(
    base_url: str, book_id: str, book_hash: str, session: tuple[str, str]
) -> str:
    url = f"{base_url}/eapi/book/{book_id}/{book_hash}/file"
    response = network.get_public_session().get(
        url,
        headers=_auth_headers(session),
        cookies=_cookie_dict(session),
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    payload = _decode_json_response(response, action="download link")
    file_data = payload.get("file")
    if not isinstance(file_data, dict):
        file_data = payload
    allow = file_data.get("allowDownload")
    if allow is False or allow == 0:
        msg = "Z-Library did not allow the download (download limit reached or book unavailable)."
        raise DirectDownloadUnavailableError(msg)
    raw_link = _first_text(file_data, "downloadLink")
    if not raw_link:
        raw_link = _first_text(payload, "downloadLink", "url", "link")
    if not raw_link:
        msg = "Z-Library returned no download link."
        raise DirectDownloadUnavailableError(msg)
    link = urljoin(base_url.rstrip("/") + "/", raw_link)
    parsed = urlparse(link)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        msg = "Z-Library returned an invalid download link."
        raise DirectDownloadUnavailableError(msg)
    return link


def _fetch_book_detail(
    base_url: str, book_id: str, book_hash: str, session: tuple[str, str]
) -> dict[str, Any]:
    url = f"{base_url}/eapi/book/{book_id}/{book_hash}"
    response = network.get_public_session().get(
        url,
        headers=_auth_headers(session),
        cookies=_cookie_dict(session),
        timeout=_REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    payload = _decode_json_response(response, action="book details")
    book = payload.get("book")
    if not isinstance(book, dict):
        msg = "Z-Library returned no book details."
        raise DirectDownloadUnavailableError(msg)
    return book


class ZLibraryProvider:
    """Z-Library provider: searches its app API and downloads from signed links."""

    id = PROVIDER_ID
    display_name = DISPLAY_NAME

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
        return _base_url() is not None and _session() is not None and _is_switched_on()

    def handles(self, url: str) -> bool:
        return mirror_for_url(url, _mirrors()) is not None

    def _ensure_configured(self) -> tuple[list[str], tuple[str, str]]:
        mirrors = _mirrors()
        session = _session()
        if not mirrors or session is None:
            msg = (
                "Z-Library is not configured. Add a Z-Library mirror URL in Mirrors and set "
                "ZLIB_SESSION (remix_userid and remix_userkey) in Download Sources."
            )
            raise DirectDownloadUnavailableError(msg)
        return mirrors, session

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
        """Search Z-Library with ISBN first, then title and author queries.

        Mirrors are tried in order, with the mirror that answered last time first.
        When every mirror fails, the error names each one and why.
        """
        del book, content_type
        mirrors = _mirrors()
        session = _session()
        if not mirrors or session is None:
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
                    logger.info("Release search budget spent; skipping remaining Z-Library queries")
                    raise DirectDownloadUnavailableError(search_deadline.deadline_message())
                logger.debug("Searching Z-Library on %s: %s", base_url, query)
                try:
                    records, total = _search_page(base_url, query, filters, session)
                except DirectDownloadUnavailableError as exc:
                    if search_deadline.expired():
                        raise DirectDownloadUnavailableError(
                            search_deadline.deadline_message()
                        ) from exc
                    failures.append((base_url, str(exc)))
                    mirror_failed = True
                    break
                except requests.exceptions.RequestException as exc:
                    failures.append((base_url, f"Unable to reach Z-Library. {exc}"))
                    mirror_failed = True
                    break

                if total is not None:
                    self._total_results = total
                if records:
                    mark_working_mirror(PROVIDER_ID, base_url)
                    self._last_search_type = search_type
                    logger.info(
                        "Found %s Z-Library releases for %r on %s", len(records), query, base_url
                    )
                    return records

            if not mirror_failed:
                mark_working_mirror(PROVIDER_ID, base_url)
                return []

        forget_working_mirror(PROVIDER_ID)
        if failures:
            detail = describe_mirror_failures(failures)
            msg = f"Unable to search Z-Library on any configured mirror. {detail}"
            raise DirectDownloadUnavailableError(msg)
        return []

    def get_record(
        self,
        record_id: str,
        *,
        fetch_download_count: bool = True,
    ) -> BrowseRecord | None:
        """Reopen one Z-Library record from its ``zlib:<id>:<hash>`` ID."""
        del fetch_download_count
        ref = _parse_record_ref(record_id)
        if ref is None:
            return None
        mirrors, session = self._ensure_configured()
        book_id, book_hash = ref

        failures: list[tuple[str, str]] = []
        for base_url in ordered_mirrors(PROVIDER_ID, mirrors):
            if search_deadline.expired():
                raise DirectDownloadUnavailableError(search_deadline.deadline_message())
            try:
                book = _fetch_book_detail(base_url, book_id, book_hash, session)
            except DirectDownloadUnavailableError as exc:
                if search_deadline.expired():
                    raise DirectDownloadUnavailableError(
                        search_deadline.deadline_message()
                    ) from exc
                failures.append((base_url, str(exc)))
                continue
            except requests.exceptions.RequestException as exc:
                failures.append((base_url, f"Unable to reach Z-Library. {exc}"))
                continue

            detail = dict(book)
            detail.setdefault("id", book_id)
            detail.setdefault("hash", book_hash)
            record = _record_from_book(
                detail,
                base_url=base_url,
                requested_languages=set(),
                requested_formats=set(),
            )
            if record is None:
                failures.append((base_url, "response had no usable book details"))
                continue
            mark_working_mirror(PROVIDER_ID, base_url)
            return record

        forget_working_mirror(PROVIDER_ID)
        detail = describe_mirror_failures(failures)
        msg = f"Unable to reach Z-Library for record {book_id}:{book_hash}. {detail}"
        raise DirectDownloadUnavailableError(msg)

    def download(
        self,
        book_info: BrowseRecord,
        book_path: Path,
        progress_callback: Callable[[float], None] | None,
        cancel_flag: Event | None,
        status_callback: Callable[[str, str | None], None] | None,
    ) -> str | None:
        """Download one Z-Library record from its signed file link."""
        mirrors, session = self._ensure_configured()
        if not self.is_enabled():
            msg = "Z-Library is not enabled"
            raise RuntimeError(msg)
        ref = _parse_record_ref(book_info.id)
        if ref is None:
            msg = f"Z-Library record {book_info.id!r} has no valid book ID and hash"
            raise RuntimeError(msg)
        book_id, book_hash = ref

        def status(message: str) -> None:
            if status_callback:
                status_callback("resolving", message)

        source_base = (
            mirror_for_url(book_info.source_url, mirrors) if book_info.source_url else None
        )
        ordered = ordered_mirrors(PROVIDER_ID, mirrors)
        bases = (
            [source_base, *(base for base in ordered if base != source_base)]
            if source_base
            else ordered
        )

        failures: list[tuple[str, str]] = []
        download_link: str | None = None
        working_base: str | None = None
        for base_url in bases:
            if cancel_flag is not None and cancel_flag.is_set():
                return None
            status("Fetching Z-Library download link")
            try:
                download_link = _resolve_download_link(base_url, book_id, book_hash, session)
            except DirectDownloadUnavailableError as exc:
                if search_deadline.expired():
                    raise DirectDownloadUnavailableError(
                        search_deadline.deadline_message()
                    ) from exc
                failures.append((base_url, str(exc)))
                continue
            except requests.exceptions.RequestException as exc:
                failures.append((base_url, f"Unable to reach Z-Library. {exc}"))
                continue
            working_base = base_url
            break

        if not download_link or working_base is None:
            forget_working_mirror(PROVIDER_ID)
            if len(failures) == 1:
                raise DirectDownloadUnavailableError(failures[0][1])
            detail = describe_mirror_failures(failures)
            msg = f"Unable to get a Z-Library download link. {detail}"
            raise DirectDownloadUnavailableError(msg)

        mark_working_mirror(PROVIDER_ID, working_base)
        if cancel_flag is not None and cancel_flag.is_set():
            return None
        status("Downloading from Z-Library")
        try:
            data = downloader.download_url(
                download_link,
                book_info.size or "",
                progress_callback,
                cancel_flag,
                None,
                status_callback,
                referer=f"{working_base}/",
                use_cf_cookies=False,
            )
        except (requests.exceptions.RequestException, OSError, ValueError) as exc:
            logger.warning("Z-Library download failed for %s: %s", book_info.title, exc)
            return None
        if not data:
            logger.warning("No data received from Z-Library for %s", book_info.title)
            return None
        if cancel_flag is not None and cancel_flag.is_set():
            return None
        size = data.getbuffer().nbytes
        data.seek(0)
        head = data.read(64).lstrip().lower()
        if size < MIN_VALID_FILE_SIZE or head.startswith(_HTML_SIGNATURES):
            logger.warning("Z-Library returned an HTML page or a stub (%s bytes), not a book", size)
            return None
        try:
            with book_path.open("wb") as output:
                output.write(data.getbuffer())
        except OSError as exc:
            logger.warning("Z-Library download could not be saved for %s: %s", book_info.title, exc)
            return None
        logger.info("Downloaded Z-Library file for %s", book_info.title)
        return download_link
