"""RSS/Atom fetching and normalisation.

Pulls publicly available Manchester United news feeds and maps each entry to a
normalised record (title, summary, link, image, source, published date). Only
syndicated metadata is stored — a headline, a short summary and a link back to
the publisher — never the full copyrighted article body.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlparse

import feedparser
import httpx

from ..config import settings
from ..utils import clean_syndicated_text, http_url, parse_datetime, strip_html
from . import classify, cover_image

logger = logging.getLogger("simplyutd.rss")


class _EmbeddedImages(HTMLParser):
    """Find editorial images in syndicated HTML while skipping emojis and promo banners."""

    def __init__(self, *, base: str = "") -> None:
        super().__init__()
        self.base = base
        self.urls: list[str] = []
        self.rejected_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            attributes = dict(attrs)
            allowed_tag = cover_image.is_cover_img_attributes(attributes)
            for key in ("data-src", "data-lazy-src", "src"):
                if value := attributes.get(key):
                    resolved = http_url(value, base=self.base)
                    if not resolved:
                        continue
                    if allowed_tag and cover_image.is_cover_image_url(resolved):
                        self.urls.append(resolved)
                    else:
                        self.rejected_urls.append(resolved)


@dataclass
class FeedEntry:
    """A normalised RSS entry ready to be persisted."""

    title: str
    link: str
    summary: str = ""
    image: str | None = None
    source: str = ""
    guid: str | None = None
    category: str = "News"
    tags: list[str] = field(default_factory=list)
    published_at: datetime | None = None
    external: bool = True
    image_alternatives: list[str] = field(default_factory=list)
    prefer_preview_image: bool = False
    rejected_images: list[str] = field(default_factory=list)

    def image_urls(self) -> list[str]:
        return list(dict.fromkeys(
            url
            for value in (self.image, *self.image_alternatives)
            if (url := http_url(value)) and cover_image.is_cover_image_url(url)
        ))


def _source_name(entry: dict, feed_title: str, link: str) -> str:
    source = entry.get("source")
    if isinstance(source, dict) and source.get("title"):
        return strip_html(source["title"])[:80]
    if feed_title:
        return strip_html(feed_title)[:80]
    try:
        return urlparse(link).netloc.replace("www.", "")[:80]
    except (ValueError, AttributeError):
        return "RSS"


def _width(media: dict) -> int:
    try:
        return int(media.get("width") or 0)
    except (TypeError, ValueError):
        return 0


def _image_urls(entry: dict, link: str) -> tuple[list[str], list[str], bool]:
    """Prefer the largest Media RSS image, then try enclosures and HTML images.

    Returns ``(urls, rejected_urls, prefer_preview_image)``.
    ``prefer_preview_image`` is True when the feed carries no full-size media
    attachment (for example only inline body ``<img>`` tags or a small
    ``<media:thumbnail>`` under 480px), signalling ingestion to check the
    article's OpenGraph hero cover first.
    """
    media_candidates: list[str] = []
    rejected_candidates: list[str] = []
    has_full_media_cover = False
    for key in ("media_content", "media_thumbnail", "enclosures", "links"):
        media = [item for item in (entry.get(key) or []) if isinstance(item, dict)]
        for item in sorted(media, key=_width, reverse=True):
            if key == "links" and item.get("rel") != "enclosure":
                continue
            mime = (item.get("type") or "").lower()
            medium = (item.get("medium") or "").lower()
            if (mime and not mime.startswith("image/")) or (medium and medium != "image"):
                continue
            value = item.get("url") or item.get("href")
            resolved = http_url(value, base=link) if value else None
            if not resolved:
                continue
            if cover_image.is_cover_image_url(resolved):
                media_candidates.append(resolved)
                width = _width(item)
                if key in ("media_content", "enclosures", "links") and (width == 0 or width >= 480):
                    has_full_media_cover = True
                elif key == "media_thumbnail" and width >= 480:
                    has_full_media_cover = True
            else:
                rejected_candidates.append(resolved)

    parser = _EmbeddedImages(base=link)
    for html in (entry.get("summary"), entry.get("description")):
        if html:
            parser.feed(html)
    for content in entry.get("content") or []:
        if isinstance(content, dict) and content.get("value"):
            parser.feed(content["value"])

    urls = list(dict.fromkeys([*media_candidates, *parser.urls]))
    rejected = list(dict.fromkeys([*rejected_candidates, *parser.rejected_urls]))
    return urls, rejected, (not has_full_media_cover)


def normalize_entry(entry: dict, feed_title: str = "", category: str = "News", *, feed_url: str = "") -> FeedEntry | None:
    title = strip_html(entry.get("title", ""))
    link = http_url(entry.get("link"), base=feed_url)
    if not title or not link:
        return None
    images, rejected_images, prefer_preview = _image_urls(entry, link)
    summary_html = entry.get("summary") or entry.get("description") or ""
    summary = clean_syndicated_text(summary_html)
    tags = [strip_html(t.get("term", "")) for t in (entry.get("tags") or []) if isinstance(t, dict)]
    tags = [t for t in tags if t][:8]
    # Feeds do not ship a usable section, so derive one from what they did send.
    # An explicit non-default category stays as given.
    if category == classify.DEFAULT_CATEGORY:
        category = classify.classify(title, summary, tags)
    return FeedEntry(
        title=title[:300],
        link=link,
        summary=summary[:1200],
        image=images[0] if images else None,
        image_alternatives=images[1:],
        source=_source_name(entry, feed_title, link),
        guid=entry.get("id") or entry.get("guid") or link,
        category=category,
        tags=tags,
        published_at=parse_datetime(
            entry.get("published_parsed")
            or entry.get("updated_parsed")
            or entry.get("published")
            or entry.get("updated")
        ),
        external=True,
        prefer_preview_image=prefer_preview,
        rejected_images=rejected_images,
    )


def fetch_feed(url: str, timeout: float = 20.0) -> bytes | None:
    """Fetch a feed URL, returning raw bytes (or ``None`` on failure)."""
    try:
        response = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": settings.rss_user_agent,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            },
        )
    except Exception:  # noqa: BLE001 - a dead feed must not break ingestion
        logger.warning("Failed to fetch feed: %s", url)
        return None
    if response.status_code >= 400:
        logger.warning("Feed %s returned HTTP %s", url, response.status_code)
        return None
    return response.content


def parse_feed(url: str, *, limit: int | None = None, category: str = "News") -> list[FeedEntry]:
    """Fetch and parse a single feed into normalised entries."""
    raw = fetch_feed(url)
    if not raw:
        return []
    return parse_bytes(url, raw, limit=limit, category=category)


def parse_bytes(url: str, raw: bytes, *, limit: int | None = None, category: str = "News") -> list[FeedEntry]:
    """Parse already-fetched feed bytes into normalised entries."""
    parsed = feedparser.parse(raw)
    feed_title = strip_html(parsed.feed.get("title", "")) if parsed.feed else ""
    entries: list[FeedEntry] = []
    for entry in parsed.entries:
        normalised = normalize_entry(entry, feed_title, category, feed_url=url)
        if normalised is not None:
            entries.append(normalised)
        if limit and len(entries) >= limit:
            break
    return entries


def collect_entries(
    feeds: list[str] | None = None,
    *,
    limit_per_feed: int | None = None,
) -> list[FeedEntry]:
    """Fetch and normalise entries from the configured publisher feeds."""
    urls = feeds if feeds is not None else settings.rss_feeds
    limit = limit_per_feed or settings.news_max_per_feed

    collected: list[FeedEntry] = []
    for url in urls:
        entries = parse_feed(url, limit=limit)
        logger.info("Feed %s -> %d entries", url, len(entries))
        collected.extend(entries)
    return collected
