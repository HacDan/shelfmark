"""Challenge-page detection shared by the bypassers and the HTTP retry path.

Kept out of `internal_bypasser` so the HTTP layer can recognise an interstitial
without importing SeleniumBase: that module is imported lazily precisely because its
browser dependencies are optional, and external-bypasser setups run without them.
"""

from urllib.parse import urlparse

# Matched against lowercased text, so every entry must be lowercase.
CLOUDFLARE_INDICATORS = [
    "just a moment",
    "verify you are human",
    "verifying you are human",
    "cloudflare.com/products/turnstile",
]

DDOS_GUARD_INDICATORS = [
    "ddos-guard",
    "ddos guard",
    "checking your browser before accessing",
    "complete the manual check to continue",
    "could not verify your browser automatically",
]

OTHER_CHALLENGE_INDICATORS = [
    "diamwall",
]

# A standard hCaptcha checkbox page (used by Welib).  These are matched against
# title/body text, and against raw HTML by hcaptcha_marker.
HCAPTCHA_INDICATORS = [
    "verify you are human by completing the action below",
    "h-captcha",
    "hcaptcha",
]
_HCAPTCHA_PATH_MARKER = "/verify_captcha"

# Markers that exist only in raw markup: the bypassers scan rendered innerText, where
# a script src or a <title> never appears. The title match is scoped to the tag on
# purpose - hosts word the rest of that sentence differently, and matching "checking
# your browser" as free text would trip on any page that merely discusses a challenge.
_RAW_HTML_MARKERS = (
    "<title>checking your browser",
    "/cdn-cgi/challenge-platform",
    "/.well-known/ddos-guard/",
)

# Cloudflare's bot-detection beacon. Its script injects an iframe loading this path into
# every page a Cloudflare site serves, so a browser-rendered page - what FlareSolverr and
# the internal bypasser hand back - carries it after a *successful* solve. Real challenge
# pages load from /cdn-cgi/challenge-platform/h/... and keep their other markers, so
# discarding this one path before the scan does not hide them.
_CLOUDFLARE_BEACON_PATH = "/cdn-cgi/challenge-platform/scripts/jsd/"

# An interstitial is a few KB of markup. Past that it is a real page that happens to
# mention a marker - a protected site links its own DDoS-Guard endpoints on every page.
MAX_CHALLENGE_HTML_CHARS = 64 * 1024


def hcaptcha_marker(html: str, url: str = "") -> str | None:
    """Return a marker proving `html`/`url` is an unsolved hCaptcha page, or None.

    Unlike challenge_marker this has no size cap: Welib's rendered hCaptcha page is
    about 130 KB, mostly the normal site template around the widget.
    """
    if url:
        try:
            if _HCAPTCHA_PATH_MARKER in urlparse(url).path.lower():
                return _HCAPTCHA_PATH_MARKER
        except ValueError:
            pass
    if not html:
        return None
    lowered = html.lower()
    for indicator in HCAPTCHA_INDICATORS:
        if indicator in lowered:
            return indicator
    return None


def challenge_marker(html: str) -> str | None:
    """Return the marker proving `html` is an unsolved challenge page, or None.

    Only meaningful for a response that already carries a challenge status: the
    markers appear on protected sites' real pages too, so the status is what
    separates "blocked" from "served".
    """
    if not html or len(html) > MAX_CHALLENGE_HTML_CHARS:
        return None
    lowered = html.lower().replace(_CLOUDFLARE_BEACON_PATH, "")
    for marker in (
        *_RAW_HTML_MARKERS,
        *DDOS_GUARD_INDICATORS,
        *CLOUDFLARE_INDICATORS,
        *OTHER_CHALLENGE_INDICATORS,
    ):
        if marker in lowered:
            return marker
    return None
