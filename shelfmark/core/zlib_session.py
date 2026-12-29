"""Parse the Z-Library session cookie pair from a pasted cookie value."""

from __future__ import annotations

import re

_COOKIE_NAMES = ("remix_userid", "remix_userkey")


def parse_zlib_session(raw: object) -> tuple[str, str] | None:
    """Return ``(remix_userid, remix_userkey)`` from a pasted cookie value."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value:
        return None
    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()

    found: dict[str, str] = {}
    for part in re.split(r"[;\n]+", value):
        name, separator, cookie_value = part.strip().partition("=")
        if not separator:
            continue
        key = name.strip().lower()
        if key not in _COOKIE_NAMES:
            continue
        cleaned = cookie_value.strip().strip("\"'")
        if cleaned:
            found[key] = cleaned
    user_id = found.get("remix_userid")
    user_key = found.get("remix_userkey")
    if not user_id or not user_key:
        return None
    return user_id, user_key
