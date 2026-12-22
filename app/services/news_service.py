"""News persistence, querying and de-duplication."""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from .. import db as db_module
from ..schemas import NewsCreate, NewsUpdate
from ..utils import clean_syndicated_text, http_url, new_id, serialize, serialize_many, slugify, strip_html, utcnow
from . import classify, feed_rank
from .rss import FeedEntry

logger = logging.getLogger("simplyutd.news")


class CoverImageRequired(ValueError):
    def __init__(self) -> None:
        super().__init__("A valid cover image URL is required to publish a story.")


class NewsUpdateConflict(Exception):
    """The cover or publication status changed during an edit."""


def _unique_slug(database: Database, base: str) -> str:
    slug = slugify(base)
    candidate = slug
    counter = 1
    while database[db_module.NEWS].find_one({"slug": candidate}, {"_id": 1}):
        counter += 1
        candidate = f"{slug}-{counter}"
    return candidate


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _chronological_sort_key(doc: dict[str, Any], sort: str) -> tuple[float, float, str]:
    created_dt = _parse_dt(doc.get("created_at"))
    published_dt = _parse_dt(doc.get("published_at"))
    created_ts = created_dt.timestamp() if created_dt else -1.0
    published_ts = published_dt.timestamp() if published_dt else -1.0
    if sort == "created_at":
        return (
            created_ts if created_ts >= 0 else published_ts,
            published_ts,
            str(doc.get("id") or ""),
        )
    return (
        published_ts if published_ts >= 0 else created_ts,
        created_ts,
        str(doc.get("id") or ""),
    )


def _list_united_chronological(
    database: Database,
    *,
    status: str | None = "Published",
    category: str | None = None,
    featured: bool | None = None,
    q: str | None = None,
    source: str | None = None,
    limit: int = 20,
    skip: int = 0,
    sort: str = "created_at",
    min_items: int = 1,
    pool_size: int = 2000,
) -> tuple[list[dict[str, Any]], int]:
    """List United stories in strict chronological order (newest first)."""
    criteria: dict[str, Any] = {}
    if status == "Published":
        criteria.update(db_module.PUBLISHED_NEWS)
    elif status and status.lower() != "all":
        criteria["status"] = status
    if category and category.lower() not in {"all", ""}:
        criteria["category"] = category
    if source:
        criteria["source"] = source
    if featured is not None:
        criteria["featured"] = featured
    if q:
        criteria["$or"] = [
            {"title": {"$regex": q, "$options": "i"}},
            {"summary": {"$regex": q, "$options": "i"}},
            {"source": {"$regex": q, "$options": "i"}},
        ]

    primary_field = "created_at" if sort == "created_at" else "published_at"
    secondary_field = "published_at" if primary_field == "created_at" else "created_at"
    raw_docs = list(
        database[db_module.NEWS]
        .find(criteria, {"_id": 0})
        .sort([(primary_field, DESCENDING), (secondary_field, DESCENDING)])
        .limit(max(1, pool_size))
    )
    now = utcnow()
    gated = [doc for doc in raw_docs if feed_rank.analyse(doc, now=now).united]
    pool = gated if len(gated) >= max(1, min_items) else raw_docs
    pool.sort(key=lambda doc: _chronological_sort_key(doc, sort), reverse=True)

    total = len(pool)
    clamped_skip = max(0, skip)
    clamped_limit = max(1, min(limit, 100))
    page = pool[clamped_skip : clamped_skip + clamped_limit]
    return [_clean_story_fields(item) for item in serialize_many(page)], total


def list_news(
    database: Database,
    *,
    status: str | None = "Published",
    category: str | None = None,
    featured: bool | None = None,
    q: str | None = None,
    source: str | None = None,
    limit: int = 20,
    skip: int = 0,
    sort: str = "created_at",
    united_only: bool = True,
    min_items: int = 1,
) -> tuple[list[dict[str, Any]], int]:
    """List articles.

    When ``sort`` is ``"created_at"`` (the default — chronological order by date
    added, newest to oldest) or ``"published_at"``, United-gated public listings
    return stories strictly in chronological order without relevance or
    source-diversification reshuffling. Passing ``sort="ranked"`` opts into the
    relevance score ordering in :mod:`app.services.feed_rank`. Admin listings
    pass ``united_only=False`` to see the raw corpus in plain chronological order.
    """
    if united_only:
        if sort in {"created_at", "published_at"}:
            return _list_united_chronological(
                database,
                status=status or "Published",
                category=category,
                featured=featured,
                q=q,
                source=source,
                limit=limit,
                skip=skip,
                sort=sort,
                min_items=min_items,
            )
        items, total = feed_rank.fetch(
            database,
            limit=max(1, min(limit, 100)),
            skip=max(0, skip),
            query=q,
            category=category,
            source=source,
            featured=featured,
            status=status or "Published",
            min_items=max(1, min_items),
        )
        return [_clean_story_fields(item) for item in serialize_many(items)], total

    query: dict[str, Any] = {}
    if status and status.lower() != "all":
        query["status"] = status
    if category and category.lower() not in {"all", ""}:
        query["category"] = category
    if source:
        query["source"] = source
    if featured is not None:
        query["featured"] = featured
    if q:
        query["$or"] = [
            {"title": {"$regex": q, "$options": "i"}},
            {"summary": {"$regex": q, "$options": "i"}},
            {"source": {"$regex": q, "$options": "i"}},
        ]

    sort_field = "created_at" if sort == "created_at" else "published_at"
    secondary_field = "published_at" if sort_field == "created_at" else "created_at"
    cursor = (
        database[db_module.NEWS]
        .find(query)
        .sort([(sort_field, DESCENDING), (secondary_field, DESCENDING)])
        .skip(max(0, skip))
        .limit(max(1, min(limit, 100)))
    )
    total = database[db_module.NEWS].count_documents(query)
    return serialize_many(list(cursor)), total


def _by_id_or_slug(news_id: str) -> dict[str, Any]:
    return {"$or": [{"id": news_id}, {"slug": news_id}]}


def _clean_story_fields(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalise stored RSS title/summary/content on read so legacy records render cleanly."""
    if doc is None:
        return None
    cleaned = dict(doc)
    if isinstance(cleaned.get("title"), str):
        cleaned["title"] = strip_html(cleaned["title"])
    if isinstance(cleaned.get("summary"), str):
        cleaned["summary"] = clean_syndicated_text(cleaned["summary"])
    if isinstance(cleaned.get("content"), str):
        cleaned["content"] = clean_syndicated_text(cleaned["content"])
    return cleaned


def get_news(database: Database, news_id: str, *, public: bool = False) -> dict[str, Any] | None:
    query = _by_id_or_slug(news_id)
    if public:
        query.update(db_module.PUBLISHED_NEWS)
    return _clean_story_fields(serialize(database[db_module.NEWS].find_one(query)))


def body_of(doc: dict[str, Any]) -> str:
    """The text shown on an article page: syndicated content, else the summary."""
    return clean_syndicated_text(doc.get("content") or doc.get("summary") or "")


def minutes_ago(value: datetime | None, *, now: datetime | None = None) -> int:
    """Minutes between ``value`` and now, clamped at zero."""
    if not isinstance(value, datetime):
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    reference = now or utcnow()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return max(0, int((reference - value).total_seconds() // 60))


def story_card(doc: dict[str, Any]) -> dict[str, Any]:
    """Compact shape used by the "related stories" strips."""
    return {
        "id": doc.get("id"),
        "slug": doc.get("slug"),
        "title": strip_html(doc.get("title")) if isinstance(doc.get("title"), str) else doc.get("title"),
        "summary": clean_syndicated_text(doc.get("summary")) if isinstance(doc.get("summary"), str) else doc.get("summary"),
        "image": doc.get("image"),
        "source": doc.get("source"),
        "category": doc.get("category"),
        "published_at": doc.get("published_at"),
        "views": doc.get("views", 0),
    }


def live_item(doc: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Compact shape used by the "Live United" update stream."""
    title = strip_html(doc.get("title")) if isinstance(doc.get("title"), str) else doc.get("title")
    description = clean_syndicated_text(doc.get("summary") or doc.get("content") or "") or title
    return {
        "id": doc.get("id"),
        "slug": doc.get("slug"),
        "title": title,
        "description": description,
        "comments": doc.get("comments", 0),
        "time": minutes_ago(doc.get("published_at"), now=now),
        "image": doc.get("image"),
        "source": doc.get("source"),
        "source_url": doc.get("source_url"),
        "category": doc.get("category"),
        "published_at": doc.get("published_at"),
    }


def related(
    database: Database,
    doc: dict[str, Any],
    *,
    limit: int = 4,
    shape: str = "story",
) -> list[dict[str, Any]]:
    """Articles related to ``doc``.

    Matching is intentionally loose and best-effort: shared tags first, then the
    same category, then the same source, and finally the newest published
    articles, so a story page always has something to show underneath it.
    """
    base: dict[str, Any] = {
        **db_module.PUBLISHED_NEWS,
        "id": {"$ne": doc.get("id")},
    }
    tags = [tag for tag in (doc.get("tags") or []) if tag]

    filters: list[dict[str, Any] | None] = [
        {**base, "tags": {"$in": tags}} if tags else None,
        {**base, "category": doc.get("category")} if doc.get("category") else None,
        {**base, "source": doc.get("source")} if doc.get("source") else None,
        base,
    ]

    seen = {doc.get("id")}
    found: list[dict[str, Any]] = []
    for criteria in filters:
        if criteria is None or len(found) >= limit:
            continue
        cursor = (
            database[db_module.NEWS]
            .find(criteria)
            .sort("published_at", DESCENDING)
            .limit(limit * 3)
        )
        for candidate in cursor:
            if candidate.get("id") in seen:
                continue
            seen.add(candidate.get("id"))
            found.append(candidate)
            if len(found) >= limit:
                break

    serialised = serialize_many(found)
    # Related stories should be about the club too. ``min_items=1`` keeps the
    # strip populated when the corpus is small, so a story page never loses its
    # "read next" block to a gate.
    serialised = united_only(serialised, min_items=1)
    if shape == "live":
        return [live_item(item) for item in serialised]
    return [story_card(item) for item in serialised]


def detail(
    database: Database,
    doc: dict[str, Any],
    *,
    limit: int = 4,
    shape: str = "story",
) -> dict[str, Any]:
    """Full article payload for the story/live detail pages."""
    return {
        **doc,
        "body": body_of(doc),
        "related": related(database, doc, limit=limit, shape=shape),
    }


def increment_views(database: Database, news_id: str) -> dict[str, Any] | None:
    doc = database[db_module.NEWS].find_one_and_update(
        {**_by_id_or_slug(news_id), **db_module.PUBLISHED_NEWS},
        {"$inc": {"views": 1}},
        return_document=ReturnDocument.AFTER,
    )
    return serialize(doc)


def ticker(database: Database, limit: int = 6) -> list[dict[str, Any]]:
    docs, _ = feed_rank.fetch(database, limit=limit, min_items=1, max_per_source=2)
    return [{"id": d.get("id"), "title": strip_html(d.get("title")) if isinstance(d.get("title"), str) else d.get("title")} for d in docs]


def ranked(database: Database, *, limit: int = 12, skip: int = 0) -> list[dict[str, Any]]:
    """A page of the United-first feed, used by the home page slices."""
    docs, _ = feed_rank.fetch(database, limit=limit, skip=skip, min_items=1)
    return serialize_many(docs)


#: Target recency window for the home-page big-screen lead story (25 min – 3 hours),
#: plus progressive fallback horizons when no story sits inside that window.
LEAD_MIN_AGE_HOURS = 25.0 / 60.0
LEAD_MAX_AGE_HOURS = 3.0
LEAD_FALLBACK_WINDOWS_HOURS: tuple[float, ...] = (3.0, 6.0, 12.0, 24.0)
LEAD_FEATURED_BONUS = 25.0


def _story_age_hours(value: Any, now: datetime) -> float:
    if not isinstance(value, datetime):
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return 24.0 * 30.0
        else:
            return 24.0 * 30.0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return max(0.0, (now - value).total_seconds() / 3600.0)


def _lead_importance(doc: dict[str, Any], analysis: feed_rank.Analysis, age_hours: float) -> float:
    """Importance score inside a recent window.

    Within the 25min-3h lead window, editorial significance (club relevance,
    publisher quality, featured flag and reader engagement) dominates, with a
    gentle nudge toward stories sitting right in the 25min-3h sweet spot and
    recency acting as the tiebreaker.
    """
    sweet_spot = 4.0 if LEAD_MIN_AGE_HOURS <= age_hours <= LEAD_MAX_AGE_HOURS else 0.0
    featured = LEAD_FEATURED_BONUS if doc.get("featured") else 0.0
    return (
        featured
        + analysis.relevance
        + analysis.quality * 1.5
        + analysis.engagement
        + analysis.recency * 0.35
        + sweet_spot
    )


def home_story_item(doc: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Serialised card shape for ``GET /api/home`` lead and story strips."""
    title = strip_html(doc.get("title")) if isinstance(doc.get("title"), str) else doc["title"]
    description = clean_syndicated_text(doc.get("summary") or doc.get("content") or "") or None
    added_or_published = _parse_dt(doc.get("created_at")) or _parse_dt(doc.get("published_at"))
    return {
        "id": doc["id"],
        "image": doc.get("image"),
        "title": title,
        "description": description,
        "sponsor": doc.get("source") or "SimplyUtd",
        "time": minutes_ago(added_or_published, now=now),
        "category": doc.get("category"),
        "published_at": doc.get("published_at"),
        "created_at": doc.get("created_at"),
    }


def latest_united(
    database: Database,
    *,
    limit: int = 24,
    exclude_ids: set[str] | None = None,
    min_items: int = 1,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return the newest published United stories strictly sorted by date added descending.

    Used by the home-page "More Stories" strip so every newly added story appears
    immediately in pure chronological order (newest to oldest).
    """
    reference = now or utcnow()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)

    excluded = exclude_ids or set()
    recent_docs = serialize_many(
        list(
            database[db_module.NEWS]
            .find(db_module.PUBLISHED_NEWS, {"_id": 0})
            .sort([("created_at", DESCENDING), ("published_at", DESCENDING)])
            .limit(max(100, limit * 8))
        )
    )
    filtered = [doc for doc in recent_docs if doc.get("id") and doc["id"] not in excluded]
    united_docs = [doc for doc in filtered if feed_rank.analyse(doc, now=reference).united]
    pool = united_docs if len(united_docs) >= min_items else filtered
    pool.sort(key=lambda doc: _chronological_sort_key(doc, "created_at"), reverse=True)
    return pool[:limit]


def pick_home_lead(
    database: Database,
    *,
    fallback_pool: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Pick the most important United story from 25 minutes to 3 hours ago.

    Searches recent published stories with cover artwork first so a major
    story within 25min-3h wins the big-screen hero slot over multi-day
    articles. If nothing sits inside 25min-3h, widens progressively to
    <=3h (including brand-new stories) -> 6h -> 12h -> 24h -> the top ranked
    United pool so the hero is never blank.
    """
    reference = now or utcnow()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)

    recent_docs = list(
        database[db_module.NEWS]
        .find(db_module.PUBLISHED_NEWS, {"_id": 0})
        .sort("published_at", DESCENDING)
        .limit(200)
    )

    scored: list[tuple[float, float, dict[str, Any], bool]] = []
    for raw in recent_docs:
        age = _story_age_hours(raw.get("published_at"), reference)
        analysis = feed_rank.analyse(raw, now=reference)
        importance = _lead_importance(raw, analysis, age)
        scored.append((age, importance, raw, analysis.united))

    united_pool = [row for row in scored if row[3]]
    candidates = united_pool if united_pool else scored

    primary_window = [
        row for row in candidates if LEAD_MIN_AGE_HOURS <= row[0] <= LEAD_MAX_AGE_HOURS
    ]
    if primary_window:
        best = max(primary_window, key=lambda row: row[1])[2]
        return serialize(best)

    for horizon in LEAD_FALLBACK_WINDOWS_HOURS:
        in_window = [row for row in candidates if row[0] <= horizon]
        if in_window:
            best = max(in_window, key=lambda row: row[1])[2]
            return serialize(best)

    if fallback_pool:
        return fallback_pool[0]
    if candidates:
        best = max(candidates, key=lambda row: row[1] - row[0] * 0.5)[2]
        return serialize(best)
    return None


def category_counts(database: Database, *, pool_size: int = 2000) -> dict[str, Any]:
    """How many club-relevant stories sit in each section.

    Counted over the same United-gated published pool used by ``list_news`` so
    the numbers on the section tabs match the lists the tabs actually open.
    Sections are returned in descending size, with the generic "News" bucket
    always last.
    """
    raw_docs = list(
        database[db_module.NEWS]
        .find(db_module.PUBLISHED_NEWS, {"_id": 0})
        .sort([("created_at", DESCENDING), ("published_at", DESCENDING)])
        .limit(max(1, pool_size))
    )
    now = utcnow()
    gated = [doc for doc in raw_docs if feed_rank.analyse(doc, now=now).united]
    docs = gated if gated else raw_docs

    counts: Counter[str] = Counter()
    for doc in docs:
        counts[str(doc.get("category") or classify.DEFAULT_CATEGORY)] += 1

    names = sorted(
        counts,
        key=lambda name: (name == classify.DEFAULT_CATEGORY, -counts[name], name),
    )
    return {
        "categories": [{"name": name, "count": counts[name]} for name in names],
        "total": len(docs),
    }


def united_only(docs: list[dict[str, Any]], *, min_items: int = 5) -> list[dict[str, Any]]:
    """Filter an already-ordered pool down to United articles.

    Order is preserved, which is what "trending" needs: the point there is
    engagement rank, not editorial rank. When the pool is too small to afford
    the filter (cold database, quiet news day) the original list is returned so
    the panel is never empty.
    """
    gated = [doc for doc in docs if feed_rank.analyse(doc).united]
    return gated if len(gated) >= min_items else docs


def create_news(database: Database, payload: NewsCreate, *, external: bool = False) -> dict[str, Any]:
    image = http_url(payload.image)
    if payload.status == "Published" and not image:
        raise CoverImageRequired()
    now = utcnow()
    doc = {
        "id": new_id(),
        "slug": _unique_slug(database, payload.title),
        "views": 0,
        "comments": 0,
        "external": external,
        "published_at": now if payload.status == "Published" else None,
        "created_at": now,
        "updated_at": now,
        **payload.model_dump(),
        "image": image,
    }
    if not doc["source_url"]:
        # MongoDB's sparse unique source index still indexes explicit null/empty values.
        del doc["source_url"]
    doc.update(feed_rank.annotate(doc, now=now))
    database[db_module.NEWS].insert_one(doc)
    return serialize(doc)  # type: ignore[return-value]


def update_news(database: Database, news_id: str, payload: NewsUpdate) -> dict[str, Any] | None:
    collection = database[db_module.NEWS]
    existing = collection.find_one(_by_id_or_slug(news_id))
    if existing is None:
        return None

    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    if "image" in payload.model_fields_set:
        updates["image"] = http_url(payload.image)
    change: dict[str, Any] = {"$set": updates}
    unset = {}
    if "image" in updates and updates["image"] != existing.get("image"):
        unset["image_source_key"] = ""
    if "source_url" in payload.model_fields_set and not payload.source_url:
        updates.pop("source_url", None)
        unset["source_url"] = ""
    if unset:
        change["$unset"] = unset
    if not updates and not unset:
        return serialize(existing)

    status = updates.get("status", existing.get("status"))
    if status == "Published" and not http_url(updates.get("image", existing.get("image"))):
        raise CoverImageRequired()
    updates["updated_at"] = utcnow()
    if status == "Published" and not existing.get("published_at"):
        updates["published_at"] = updates["updated_at"]
    # Compare both inputs to the publishing rule so simultaneous edits cannot
    # separately publish a draft and remove its cover.
    doc = collection.find_one_and_update(
        {"_id": existing["_id"], "status": existing.get("status"), "image": existing.get("image")},
        change,
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        raise NewsUpdateConflict()
    fields = feed_rank.annotate(doc)
    collection.update_one({"_id": doc["_id"]}, {"$set": fields})
    doc.update(fields)
    return serialize(doc)


def delete_news(database: Database, news_id: str) -> bool:
    result = database[db_module.NEWS].delete_one({"$or": [{"id": news_id}, {"slug": news_id}]})
    return result.deleted_count > 0


def entry_exists(database: Database, entry: FeedEntry) -> bool:
    identities = [{"source_url": entry.link}]
    if entry.guid:
        identities.append({"guid": entry.guid})
    return database[db_module.NEWS].find_one({"$or": identities}, {"_id": 1}) is not None


def upsert_entry(
    database: Database, entry: FeedEntry, *, image_url: str | None = None, image_source_key: str | None = None
) -> bool:
    """Publish one RSS entry only after its image has been mirrored."""
    image = http_url(image_url)
    if not image or not image.lower().startswith("https://") or not image_source_key or entry_exists(database, entry):
        return False

    now = utcnow()
    published = entry.published_at or now
    doc = {
        "id": new_id(),
        "slug": _unique_slug(database, entry.title),
        "title": entry.title,
        "summary": entry.summary,
        "content": None,
        "image": image,
        "image_source_key": image_source_key,
        "source": entry.source,
        "source_url": entry.link,
        "category": entry.category,
        "tags": entry.tags,
        "author": None,
        "status": "Published",
        "featured": False,
        "views": 0,
        "comments": 0,
        "external": True,
        **({"guid": entry.guid} if entry.guid else {}),
        "published_at": published,
        "created_at": now,
        "updated_at": now,
    }
    # Store the relevance verdict so the corpus can be inspected and filtered
    # in Mongo without re-scoring on every request.
    doc.update(feed_rank.annotate(doc, now=now))
    try:
        database[db_module.NEWS].insert_one(doc)
    except DuplicateKeyError:
        return False
    return True


def external_retention_cutoff(now: datetime, *, keep_days: int = 45) -> datetime:
    return now - timedelta(days=keep_days)


def prune_external(database: Database, *, keep_days: int = 45) -> int:
    """Delete machine-ingested articles outside the retention window."""
    cutoff = external_retention_cutoff(utcnow(), keep_days=keep_days)
    result = database[db_module.NEWS].delete_many(
        {"external": True, "published_at": {"$lt": cutoff}}
    )
    return result.deleted_count
