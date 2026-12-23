"""Mirror ordering, ownership and failure reporting for direct-download search.

Providers read a list of user-configured mirrors. A search tries the mirror that
answered last time first, then the rest in the user's order. When every mirror
fails, the error names each mirror and why.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from collections.abc import Iterable

_last_good_mirror: dict[str, str] = {}


def normalize_mirrors(mirrors: Iterable[str]) -> list[str]:
    """Return cleaned mirror base URLs without duplicates, in order."""
    normalized: list[str] = []
    for mirror in mirrors:
        if not isinstance(mirror, str):
            continue
        base = mirror.strip().rstrip("/")
        if base and base not in normalized:
            normalized.append(base)
    return normalized


def ordered_mirrors(provider_id: str, mirrors: Iterable[str]) -> list[str]:
    """Put the mirror that answered last time first, then the user's order."""
    bases = normalize_mirrors(mirrors)
    last_good = _last_good_mirror.get(provider_id)
    if last_good in bases:
        return [last_good, *(base for base in bases if base != last_good)]
    return bases


def mark_working_mirror(provider_id: str, mirror: str) -> None:
    """Remember the mirror that last answered for a provider."""
    base = mirror.strip().rstrip("/")
    if base:
        _last_good_mirror[provider_id] = base


def forget_working_mirror(provider_id: str) -> None:
    """Drop the remembered mirror for a provider."""
    _last_good_mirror.pop(provider_id, None)


def url_matches_base(url: str, base_url: str) -> bool:
    """Return True when ``url`` has ``base_url``'s scheme, host and port."""
    if not url or not base_url:
        return False
    try:
        parsed, base = urlparse(url), urlparse(base_url)
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and parsed.scheme == base.scheme
        and (parsed.hostname or "").lower().rstrip(".") == (base.hostname or "").lower().rstrip(".")
        and parsed.port == base.port
    )


def mirror_for_url(url: str, mirrors: Iterable[str]) -> str | None:
    """Return the configured mirror that owns ``url``, if any."""
    for base in normalize_mirrors(mirrors):
        if url_matches_base(url, base):
            return base
    return None


def describe_mirror_failures(failures: Iterable[tuple[str, str]]) -> str:
    """Turn (mirror, reason) pairs into one line that names every mirror."""
    parts: list[str] = []
    for mirror, reason in failures:
        text = " ".join(str(reason or "").split()) or "unavailable"
        parts.append(f"{mirror} ({text})")
    return "; ".join(parts)
