"""Optional Ninetile hCaptcha token solver for the protection bypasser.

The browser bypasser calls this module when it sees an hCaptcha page and an API
key is configured. A solved token is put into the page's hidden hCaptcha
response field, then the page's own form is submitted. If the service is not
configured, fails, or returns a token the site rejects, the bypasser continues
with its normal browser flow and the interactive Shelfmark window.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse

import requests

from shelfmark.core.config import config
from shelfmark.core.logger import setup_logger
from shelfmark.download import network

if TYPE_CHECKING:
    from threading import Event

logger = setup_logger(__name__)

_API_BASE = "https://api.ninetile.io"
_REQUEST_TIMEOUT = (10, 30)
_POLL_INTERVAL_SECONDS = 3.0
# Keep this short so a stuck solve falls back to the browser window quickly.
_DEFAULT_TIMEOUT_SECONDS = 30.0
_TERMINAL_STATUSES = frozenset({"failed", "cancelled", "expired"})


@dataclass(frozen=True)
class SolvedHcaptcha:
    """A token from the solver service and the user agent that obtained it."""

    token: str
    user_agent: str | None = None


def _config_value(key: str) -> str | None:
    raw = config.get(key)
    if not isinstance(raw, str):
        return None
    value = raw.strip().strip('"')
    return value or None


def solver_configured() -> bool:
    """Whether an hCaptcha solver API key is saved."""
    return _config_value("HCAPTCHA_SOLVER_API_KEY") is not None


def _redact(text: str, api_key: str) -> str:
    return text.replace(api_key, "REDACTED") if api_key else text


def _cancelled(cancel_flag: Event | None) -> bool:
    return cancel_flag is not None and cancel_flag.is_set()


def _wait(seconds: float, cancel_flag: Event | None) -> bool:
    """Sleep for up to ``seconds``. Return True when cancellation arrives."""
    if seconds <= 0:
        return _cancelled(cancel_flag)
    if cancel_flag is None:
        time.sleep(seconds)
        return False
    return cancel_flag.wait(seconds)


def _request_json(
    session: Any,
    method: str,
    url: str,
    *,
    api_key: str,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, int | None]:
    """Send one solver API request. Return (JSON object or None, HTTP status)."""
    try:
        response = session.request(
            method,
            url,
            headers=headers,
            json=payload,
            timeout=_REQUEST_TIMEOUT,
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as exc:
        logger.warning("hCaptcha solver request failed: %s", _redact(str(exc), api_key))
        return None, None
    status_code = getattr(response, "status_code", None)
    try:
        body = response.json()
    except TypeError, ValueError:
        logger.warning(
            "hCaptcha solver returned a non-JSON response (HTTP %s)",
            status_code if status_code is not None else "unknown",
        )
        return None, status_code
    if not isinstance(body, dict):
        logger.warning(
            "hCaptcha solver returned an unexpected response (HTTP %s)",
            status_code if status_code is not None else "unknown",
        )
        return None, status_code
    return body, status_code


def _error_detail(body: dict[str, Any]) -> str:
    error = body.get("error")
    if isinstance(error, dict):
        parts = [str(error.get(key) or "").strip() for key in ("code", "message", "reason")]
        return ": ".join(part for part in parts if part) or "solve failed"
    if error:
        return str(error)
    return "solve failed"


def _log_http_failure(status_code: int | None, body: dict[str, Any], api_key: str) -> None:
    detail = _redact(_error_detail(body), api_key)
    logger.warning(
        "Ninetile hCaptcha solver returned HTTP %s: %s",
        status_code,
        detail,
    )


def _solved(body: dict[str, Any]) -> SolvedHcaptcha | None:
    if body.get("status") != "solved":
        return None
    token = body.get("token")
    if not isinstance(token, str) or not token.strip():
        logger.warning("Ninetile hCaptcha solver reported success without a token")
        return None
    user_agent = body.get("user_agent")
    return SolvedHcaptcha(
        token=token.strip(),
        user_agent=user_agent.strip()
        if isinstance(user_agent, str) and user_agent.strip()
        else None,
    )


def _cancel(session: Any, api_key: str, solve_id: str) -> None:
    """Best-effort cancel of a Ninetile solve that is no longer needed."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    try:
        session.request(
            "DELETE",
            f"{_API_BASE}/v1/solves/{quote(solve_id, safe='')}",
            headers=headers,
            timeout=(5, 10),
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as exc:
        logger.debug("Could not cancel Ninetile hCaptcha solve: %s", _redact(str(exc), api_key))


def _solve_ninetile(
    session: Any,
    api_key: str,
    url: str,
    sitekey: str,
    *,
    deadline: float,
    cancel_flag: Event | None,
) -> SolvedHcaptcha | None:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body, status_code = _request_json(
        session,
        "POST",
        f"{_API_BASE}/v1/solves",
        api_key=api_key,
        headers=headers,
        payload={"type": "hcaptcha", "sitekey": sitekey, "url": url},
    )
    if body is None:
        return None
    if status_code is not None and status_code >= 400:
        _log_http_failure(status_code, body, api_key)
        return None
    if solved := _solved(body):
        return solved

    solve_id = body.get("id")
    if not isinstance(solve_id, str) or not solve_id.strip():
        logger.warning("Ninetile hCaptcha solver did not return a solve ID")
        return None
    solve_id = solve_id.strip()
    solve_status = body.get("status")
    if isinstance(solve_status, str) and solve_status in _TERMINAL_STATUSES:
        logger.warning(
            "Ninetile hCaptcha solver failed before polling: %s",
            _redact(_error_detail(body), api_key),
        )
        return None

    poll_url = f"{_API_BASE}/v1/solves/{quote(solve_id, safe='')}"
    while True:
        if _cancelled(cancel_flag):
            _cancel(session, api_key, solve_id)
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("Ninetile hCaptcha solver timed out")
            _cancel(session, api_key, solve_id)
            return None
        if _wait(min(_POLL_INTERVAL_SECONDS, remaining), cancel_flag):
            _cancel(session, api_key, solve_id)
            return None

        body, status_code = _request_json(
            session,
            "GET",
            poll_url,
            api_key=api_key,
            headers=headers,
        )
        if body is None:
            _cancel(session, api_key, solve_id)
            return None
        if status_code is not None and status_code >= 400:
            _log_http_failure(status_code, body, api_key)
            _cancel(session, api_key, solve_id)
            return None
        if solved := _solved(body):
            return solved
        solve_status = body.get("status")
        if isinstance(solve_status, str) and solve_status in _TERMINAL_STATUSES:
            logger.warning(
                "Ninetile hCaptcha solver did not solve the challenge: %s",
                _redact(_error_detail(body), api_key),
            )
            return None
        if solve_status not in ("pending", "solving"):
            logger.warning("Ninetile hCaptcha solver returned unknown status %r", solve_status)
            _cancel(session, api_key, solve_id)
            return None


def solve_hcaptcha(
    url: str,
    sitekey: str,
    *,
    cancel_flag: Event | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> SolvedHcaptcha | None:
    """Ask Ninetile for an hCaptcha token for ``url`` and ``sitekey``.

    Returns None when no solver is configured, the request fails, the solver
    rejects the challenge, or the wait is cancelled. Callers then continue with
    the normal browser flow and interactive Shelfmark window.
    """
    api_key = _config_value("HCAPTCHA_SOLVER_API_KEY")
    if not api_key or _cancelled(cancel_flag):
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        logger.warning("Refusing to send an invalid hCaptcha page URL to the solver")
        return None
    sitekey = sitekey.strip()
    if not sitekey:
        logger.warning("Refusing to send an empty hCaptcha sitekey to the solver")
        return None

    host = parsed.hostname or "the site"
    logger.info("Requesting an hCaptcha token from Ninetile for %s", host)
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    session = network.get_public_session()
    try:
        return _solve_ninetile(
            session,
            api_key,
            url,
            sitekey,
            deadline=deadline,
            cancel_flag=cancel_flag,
        )
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.warning("hCaptcha solver failed unexpectedly: %s", _redact(str(exc), api_key))
        return None
