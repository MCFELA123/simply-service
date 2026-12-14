"""Validation rules that distinguish real story covers from inline or promo assets.

Publisher RSS feeds and article pages frequently include non-editorial graphics
alongside or instead of a real hero photo — WordPress emoji PNGs, author
avatars, 1x1 tracking pixels, and wide social-follow / QR footer banners (for
example 1600x400 "Follow us on Facebook / Bluesky" strips). Every candidate URL,
HTML ``<img>`` tag, OpenGraph tag, and Cloudinary upload response passes through
these checks so junk images are rejected rather than mirrored or published.
"""
from __future__ import annotations

import re
from hashlib import sha256
from urllib.parse import unquote, urlsplit

from ..utils import http_url

MIN_COVER_WIDTH = 200
MIN_COVER_HEIGHT = 120
MAX_COVER_ASPECT_RATIO = 3.2
MIN_COVER_ASPECT_RATIO = 0.35

# Known syndicated promo banners and 72x72 WordPress emoji assets previously
# mirrored before cover-image validation existed.
KNOWN_BAD_IMAGE_URLS = (
    "https://thepeoplesperson.com/wp-content/uploads/2026/11/social-footer-working-qr.jpg",
)
KNOWN_BAD_IMAGE_KEYS: frozenset[str] = frozenset(
    {
        *(sha256(url.encode()).hexdigest() for url in KNOWN_BAD_IMAGE_URLS),
        "2dd41847565b4e830f81faf629a4c62e93fb51192e48645cfb4c17a1e697e9d8",
        "bc2f862e1c4652bb0011222277eb70acdd6100d1cc9ce5cd8e65dbd309435a26",
        "e0fd62550976516d0cfa79fe6c5a07ece576c2a5386d9e9cbbf0e57f7aed8164",
        "2a63638d7b127346778607096ca2527357acff73a983fb3c91cd01665e06b7d3",
        "ef12473e97862b07d426444dd68f457cf5be60be19e874bdd8529f1d47fa244b",
        "891be5121ffc05f7506f37a6fc88d3867be74f78e837e52ea48f67c18a5b63a4",
        "805dad8f2fafe5c09276d14be1eb4e17abe149425b7ffaf18eeeb2a6099d9466",
        "c0668f321b5a4beabb963e0b6fa683231c3fa4d751570924c5b2d9812ee33665",
        "82b89f27b5eba725b35da1f80689c263758a972c0ccb519ac861e977a8902280",
        "d98c7ada5b60a9e996878afb9192ed4c9080edcdeb62627372387b6642c86e8a",
        "15845aa7fe1d0a57df197440bd55fa9c04be93aae428fdf0a79222dd75466bb1",
        "51b098fef5aec8d255429428f96c9b1f00eaff952628314a107517c0aa93e8a4",
        "45de267a11879e1f527043d81eaee155a692379f7b6664ef50a70cc0335b2266",
        "35417aa23aa603c4726b9884cf103ec61cf83e75cdf14a4e6dad94d6acefed1f",
    }
)

_BLOCKED_HOSTS = (
    "s.w.org",
    "gravatar.com",
    "twemoji.maxcdn.com",
    "feeds.feedburner.com",
    "pixel.wp.com",
    "stats.wp.com",
    "doubleclick.net",
    "googlesyndication.com",
    "scorecardresearch.com",
)

_BLOCKED_PATH_PARTS = (
    "/images/core/emoji/",
    "/wp-includes/images/smilies/",
    "/twemoji/",
    "/emoji/",
    "/avatar/",
    "/avatars/",
)

_BLOCKED_FILENAME_RE = re.compile(
    r"(?:"
    r"social[-_]footer"
    r"|social[-_]banner"
    r"|promo[-_]banner"
    r"|footer[-_]banner"
    r"|follow[-_]us"
    r"|qrcode"
    r"|(?:^|[-_])qr(?:[-_.]|$)"
    r"|(?:^|[-_])(?:favicon|apple-touch-icon|site-icon|site-logo|default-logo|placeholder|spacer|blank|pixel|1x1)(?:[-_.\d]|$)"
    r")",
    re.IGNORECASE,
)

_NON_COVER_CLASS_TOKENS = (
    "wp-smiley",
    "wp-emoji",
    "emoji",
    "avatar",
    "gravatar",
    "site-logo",
    "custom-logo",
    "social-footer",
    "ad-banner",
)

_TINY_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|(?:max-)?(?:width|height)\s*:\s*0*(?:1(?:\.0+)?em|[0-9]{1,2}px)(?:\s|;|$))",
    re.IGNORECASE,
)

_PIXEL_DIM_RE = re.compile(r"^\s*(\d+)(?:px)?\s*$", re.IGNORECASE)

_NON_COVER_ALT_RE = re.compile(
    r"(?:^follow\s+(?:us|the|@)|follow\s+us\s+on|scan\s+the\s+qr|qr\s+code)",
    re.IGNORECASE,
)


def parse_pixel_int(value: str | int | None) -> int | None:
    """Parse an integer pixel dimension; ignore percentages and empty strings."""
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    match = _PIXEL_DIM_RE.match(value)
    if not match:
        return None
    parsed = int(match.group(1))
    return parsed if parsed > 0 else None


def is_valid_cover_dimensions(width: int | None, height: int | None) -> bool:
    """Return True when pixel dimensions look like an editorial cover photo."""
    if not width or not height:
        return False
    if width < MIN_COVER_WIDTH or height < MIN_COVER_HEIGHT:
        return False
    ratio = width / height
    return MIN_COVER_ASPECT_RATIO <= ratio <= MAX_COVER_ASPECT_RATIO


def is_non_cover_alt(alt: str | None) -> bool:
    """Detect alt text describing a social-follow banner or QR graphic."""
    if not isinstance(alt, str):
        return False
    cleaned = " ".join(alt.split()).lower()
    if not cleaned:
        return False
    if cleaned.startswith(("follow ", "follow	")):
        return True
    return any(
        phrase in cleaned
        for phrase in (
            "follow us on",
            "follow us @",
            "scan the qr",
            "qr code",
        )
    )


def is_cover_image_url(value: str | None, *, base: str | None = None) -> bool:
    """Return True if ``value`` is a plausible article cover image URL."""
    url = http_url(value, base=base)
    if not url:
        return False
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if any(host == blocked or host.endswith(f".{blocked}") for blocked in _BLOCKED_HOSTS):
        return False

    path = unquote(parsed.path or "").lower()
    if path.endswith((".svg", ".ico")):
        return False
    if any(part in path for part in _BLOCKED_PATH_PARTS):
        return False

    filename = path.rsplit("/", 1)[-1]
    if filename and _BLOCKED_FILENAME_RE.search(filename):
        return False
    return True


def is_cover_img_attributes(
    attrs: dict[str, str | None], *, url: str | None = None, base: str | None = None
) -> bool:
    """Validate an HTML ``<img>`` element from syndicated RSS content."""
    classes = (attrs.get("class") or "").lower()
    if classes and any(token in classes for token in _NON_COVER_CLASS_TOKENS):
        return False

    style = attrs.get("style") or ""
    if style and _TINY_STYLE_RE.search(style):
        return False

    if is_non_cover_alt(attrs.get("alt")) or is_non_cover_alt(attrs.get("title")):
        return False

    width = parse_pixel_int(attrs.get("width"))
    height = parse_pixel_int(attrs.get("height"))
    if width is not None and width < MIN_COVER_WIDTH:
        return False
    if height is not None and height < MIN_COVER_HEIGHT:
        return False
    if width is not None and height is not None and not is_valid_cover_dimensions(width, height):
        return False

    if url is not None and not is_cover_image_url(url, base=base):
        return False
    return True
