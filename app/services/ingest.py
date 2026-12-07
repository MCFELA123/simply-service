"""RSS ingestion orchestration and background scheduler."""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from threading import Lock
from typing import Any

from pymongo.database import Database

from .. import db as db_module
from ..config import settings
from ..utils import http_url, utcnow
from . import classify, cloudinary_service, feed_rank, news_sources
from .comment_service import seed_demo_comments
from .excerpt import fetch_preview
from .news_service import entry_exists, external_retention_cutoff, prune_external, upsert_entry
from .rss import collect_entries

logger = logging.getLogger("simplyutd.ingest")

META_KEY = "rss_ingest"
_INGEST_LOCK = Lock()
_MAX_FEED_IMAGES = 3


class _ImageMirrors:
    """Reuse successful uploads from Mongo and avoid duplicate attempts within a run."""

    def __init__(self, database: Database) -> None:
        self.collection = database[db_module.NEWS]
        self.cache: dict[str, str | None] = {}
        self.attempts = 0
        self.uploaded = 0
        self.last_error: str | None = None

    def get(self, candidates: list[str]) -> tuple[str, str] | None:
        for source in candidates:
            key = cloudinary_service.image_key(source)
            if key not in self.cache:
                existing = self.collection.find_one({"image_source_key": key}, {"image": 1})
                image = http_url(existing.get("image")) if existing else None
                if not image or not image.lower().startswith("https://"):
                    self.attempts += 1
                    image = cloudinary_service.upload_remote(source)
                    if image:
                        self.uploaded += 1
                    else:
                        self.last_error = cloudinary_service.last_error() or "Image upload failed."
                self.cache[key] = image
            if image := self.cache[key]:
                return image, key
        return None


def run_ingest(database: Database, *, mirror_images: bool | None = None) -> dict[str, Any]:
    """Fetch enabled feeds and publish only new stories with a stored image."""
    # The scheduler and manual trigger share a process. Don't upload the same
    # image twice if they fire together; Mongo's unique indexes also dedupe writes.
    with _INGEST_LOCK:
        return _run_ingest(database, mirror_images=mirror_images)


def _run_ingest(database: Database, *, mirror_images: bool | None) -> dict[str, Any]:
    started = utcnow()
    urls = news_sources.enabled_urls(database)
    mirror = settings.ingest_mirror_images if mirror_images is None else mirror_images
    mirrors = _ImageMirrors(database)
    entries = []
    status = "ok"
    if not mirror:
        status = "mirroring_disabled"
    elif not cloudinary_service.is_configured():
        status = "cloudinary_unavailable"
        mirrors.last_error = "Set CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET."
    else:
        entries = collect_entries(feeds=urls)

    counts: Counter[str] = Counter()
    cutoff = external_retention_cutoff(started)
    preview_budget = max(0, settings.news_excerpt_max) if settings.news_fetch_excerpts else 0
    for entry in sorted(entries, key=lambda item: not item.image):
        try:
            if entry.published_at and entry.published_at < cutoff:
                counts["expired"] += 1
                continue
            if entry_exists(database, entry):
                counts["duplicates"] += 1
                continue

            candidates = entry.image_urls()[:_MAX_FEED_IMAGES]
            hosted = mirrors.get(candidates)
            short_summary = len(entry.summary) < settings.news_excerpt_min_summary
            preview_image = None
            if preview_budget and (not hosted or short_summary):
                preview_budget -= 1
                preview = fetch_preview(entry.link)
                description = preview["description"] if short_summary else None
                if description:
                    entry.summary = description
                if not hosted:
                    preview_image = http_url(preview["image"])
                    if preview_image and preview_image not in candidates:
                        hosted = mirrors.get([preview_image])
                counts["enriched"] += bool(description or preview_image)

            if not hosted:
                counts["mirror_failed" if candidates or preview_image else "missing_images"] += 1
                continue
            image_url, image_key = hosted
            if upsert_entry(database, entry, image_url=image_url, image_source_key=image_key):
                counts["inserted"] += 1
            else:
                counts["duplicates"] += 1
        except Exception:  # noqa: BLE001 - one bad entry must not stop ingestion
            logger.exception("Failed to process an RSS entry")
            counts["errors"] += 1

    if mirrors.attempts and not mirrors.uploaded and counts["mirror_failed"] and not counts["inserted"]:
        status = "image_upload_failed"

    pruned = 0
    try:
        pruned = prune_external(database)
    except Exception:  # noqa: BLE001
        logger.debug("Prune failed", exc_info=True)

    # Keep the whole corpus scored: anything stored before the ranking algorithm
    # existed (or edited by hand since) gets its United verdict filled in here so
    # the feed never has to fall back to a plain date sort.
    scored = 0
    try:
        scored = feed_rank.backfill(database)
    except Exception:  # noqa: BLE001
        logger.debug("Ranking backfill failed", exc_info=True)

    # Articles ingested before the section classifier existed still carry the
    # generic label; filing them here keeps the "all stories" page meaningful
    # without the feed having to re-download anything.
    classified = 0
    try:
        classified = classify.backfill(database)
    except Exception:  # noqa: BLE001
        logger.debug("Category backfill failed", exc_info=True)

    summary = {
        "started_at": started,
        "finished_at": utcnow(),
        "interval_minutes": settings.ingest_interval_minutes,
        "sources": len(urls),
        "fetched": len(entries),
        "enriched": counts["enriched"],
        "classified": classified,
        "inserted": counts["inserted"],
        "skipped": len(entries) - counts["inserted"],
        "duplicates": counts["duplicates"],
        "expired": counts["expired"],
        "missing_images": counts["missing_images"],
        "mirror_failed": counts["mirror_failed"],
        "errors": counts["errors"],
        "mirrored_images": mirrors.uploaded,
        "mirror_attempts": mirrors.attempts,
        "mirror_error": mirrors.last_error,
        "pruned": pruned,
        "scored": scored,
        "status": status,
    }
    try:
        seed_demo_comments(database)
    except Exception:  # noqa: BLE001 - comments are decoration, never fatal
        logger.debug("Demo comment seeding after ingest failed", exc_info=True)

    try:
        database[db_module.META].update_one(
            {"key": META_KEY},
            {"$set": {**summary, "key": META_KEY}},
            upsert=True,
        )
    except Exception:  # noqa: BLE001
        logger.debug("Could not persist ingest status", exc_info=True)

    logger.info(
        "Ingest complete: fetched=%d inserted=%d skipped=%d",
        summary["fetched"],
        summary["inserted"],
        summary["skipped"],
    )
    return summary


def last_ingest(database: Database) -> dict[str, Any] | None:
    doc = database[db_module.META].find_one({"key": META_KEY}, {"_id": 0})
    return doc


async def scheduler(database: Database) -> None:
    """Run ingestion on startup then every ``INGEST_INTERVAL_MINUTES``."""
    if not settings.ingest_enabled:
        logger.info("RSS ingestion is disabled (INGEST_ENABLED=false)")
        return

    interval = max(1, settings.ingest_interval_minutes) * 60
    # Small delay so startup (seed + index creation) settles first.
    await asyncio.sleep(3)
    while True:
        try:
            await asyncio.to_thread(run_ingest, database)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Scheduled ingestion failed")
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
