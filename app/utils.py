"""Shared helpers: id generation, slugs, dates and document serialisation."""
from __future__ import annotations

import html
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urljoin, urlsplit

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_TAG_RE = re.compile(r"<[^>]+>")
_WP_RSS_FOOTER_RE = re.compile(
    r"\s*(?:The post\s+.+?\s+appeared first on\s+.+?\.?|Read more(?:\s+at|\s+on)?\s+.+?\.?)\s*$",
    re.IGNORECASE,
)
HTTP_URL_PATTERN = re.compile(r"^https?://[^/\s?#@\\]+(?:[/?#][^\s\\]*)?\Z", re.IGNORECASE)


def http_url(value: str | None, *, base: str | None = None) -> str | None:
    """Return a usable absolute HTTP(S) URL without embedded credentials."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        url = urljoin(base, value.strip()) if base else value.strip()
        if not HTTP_URL_PATTERN.fullmatch(url):
            return None
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.port == 0:
            return None
    except ValueError:
        return None
    return url


def new_id() -> str:
    """Return a short, URL-safe unique identifier."""
    return uuid.uuid4().hex


def utcnow() -> datetime:
    """Timezone-aware current UTC time."""
    return datetime.now(timezone.utc)


def slugify(value: str, fallback: str | None = None) -> str:
    """Turn arbitrary text into a URL-friendly slug."""
    normalised = unicodedata.normalize("NFKD", value or "")
    ascii_only = normalised.encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_RE.sub("-", ascii_only.lower()).strip("-")
    if not slug:
        slug = (fallback or new_id())[:60]
    return slug[:80]


def strip_html(value: str | None) -> str:
    """Decode HTML entities, remove HTML tags (including entity-encoded ones), and collapse whitespace."""
    if not value:
        return ""
    text = value
    # Unescape up to twice so double-encoded RSS markup (e.g. &lt;span ...&gt;, &#039;)
    # is decoded and stripped cleanly.
    for _ in range(2):
        unescaped = html.unescape(text)
        text = _TAG_RE.sub(" ", unescaped)
        if text == unescaped and unescaped == value:
            break
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    return text


def clean_syndicated_text(value: str | None) -> str:
    """Clean RSS/HTML text and strip WordPress syndication footers like 'The post ... appeared first on ...'."""
    text = strip_html(value)
    if not text:
        return ""
    cleaned = _WP_RSS_FOOTER_RE.sub("", text).strip()
    return cleaned or text


def initials_from(name: str) -> str:
    """Compute the initials used by the admin inbox UI ("Sarah Thompson" -> ST)."""
    parts = [p for p in re.split(r"\s+", (name or "").strip()) if p]
    if not parts:
        return "??"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def parse_datetime(value: Any) -> datetime | None:
    """Best-effort parse of RSS/ISO datetime values into aware datetimes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        # feedparser gives struct_time; convert via datetime when possible.
        from time import mktime

        return datetime.fromtimestamp(mktime(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        for parser in (_from_isoformat, _from_email):
            parsed = parser(text)
            if parsed is not None:
                return parsed
    return None


def _from_isoformat(text: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _from_email(text: str) -> datetime | None:
    from email.utils import parsedate_to_datetime

    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def serialize(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Prepare a Mongo document for JSON output (drop ``_id``)."""
    if doc is None:
        return None
    out = {k: v for k, v in doc.items() if k != "_id"}
    return out


def serialize_many(docs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [serialize(doc) for doc in docs if doc is not None]  # type: ignore[misc]
