"""Read just the link-preview metadata from a publisher's article page."""
from __future__ import annotations

import logging
from html.parser import HTMLParser

import httpx

from ..config import settings
from ..utils import clean_syndicated_text, http_url
from . import cover_image

logger = logging.getLogger("simplyutd.excerpt")

_MAX_HTML = 300_000
_DESCRIPTION_KEYS = ("og:description", "twitter:description", "description")
_OG_IMAGE_KEYS = ("og:image:secure_url", "og:image", "og:image:url")
_TWITTER_IMAGE_KEYS = ("twitter:image", "twitter:image:src")


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        attributes = dict(attrs)
        name = (attributes.get("property") or attributes.get("name") or "").lower()
        content = (attributes.get("content") or "").strip()
        if name and content:
            self.values.setdefault(name, content)


def _valid_meta_image(
    values: dict[str, str],
    keys: tuple[str, ...],
    *,
    base_url: str,
    alt_key: str,
    width_key: str | None = None,
    height_key: str | None = None,
) -> str | None:
    if cover_image.is_non_cover_alt(values.get(alt_key)):
        return None
    if width_key and height_key:
        width = cover_image.parse_pixel_int(values.get(width_key))
        height = cover_image.parse_pixel_int(values.get(height_key))
        if width is not None and width < cover_image.MIN_COVER_WIDTH:
            return None
        if height is not None and height < cover_image.MIN_COVER_HEIGHT:
            return None
        if width is not None and height is not None and not cover_image.is_valid_cover_dimensions(width, height):
            return None
    for key in keys:
        url = http_url(values.get(key), base=base_url)
        if url and cover_image.is_cover_image_url(url):
            return url
    return None


def fetch_preview(url: str, *, timeout: float | None = None) -> dict[str, str | None]:
    """Return a short description and a candidate cover image, never the article body."""
    empty = {"description": None, "image": None}
    if not http_url(url):
        return empty
    try:
        with httpx.stream(
            "GET",
            url,
            timeout=timeout or settings.news_excerpt_timeout,
            follow_redirects=True,
            headers={
                "User-Agent": settings.rss_user_agent,
                "Accept": "text/html,application/xhtml+xml",
            },
        ) as response:
            if not response.is_success:
                return empty
            chunks = bytearray()
            for chunk in response.iter_bytes(chunk_size=8192):
                chunks.extend(chunk[:_MAX_HTML - len(chunks)])
                if len(chunks) >= _MAX_HTML or b"</head>" in chunks[-(8192 + 7):].lower():
                    break
            html = chunks.decode(response.encoding or "utf-8", errors="replace")
            base_url = str(response.url)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        logger.debug("Publisher link preview could not be fetched")
        return empty

    parser = _MetaParser()
    parser.feed(html)
    desc = next((parser.values[key] for key in _DESCRIPTION_KEYS if key in parser.values), None)
    image = _valid_meta_image(
        parser.values,
        _OG_IMAGE_KEYS,
        base_url=base_url,
        alt_key="og:image:alt",
        width_key="og:image:width",
        height_key="og:image:height",
    ) or _valid_meta_image(
        parser.values,
        _TWITTER_IMAGE_KEYS,
        base_url=base_url,
        alt_key="twitter:image:alt",
    )
    return {
        "description": clean_syndicated_text(desc)[:settings.news_excerpt_length] or None,
        "image": image,
    }
