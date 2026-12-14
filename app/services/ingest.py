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
from . import classify, cloudinary_service, cover_image, feed_rank, news_sources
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

    def __init__(self, database: Database, *, blocked_keys: set[str] | None = None) -> None:
        self.collection = database[db_module.NEWS]
        self.blocked_keys = set(cover_image.KNOWN_BAD_IMAGE_KEYS)
        if blocked_keys:
            self.blocked_keys.update(blocked_keys)
        self.cache: dict[str, str | None] = {}
        self.attempts = 0
        self.uploaded = 0
        self.last_error: str | None = None

    def get(self, candidates: list[str]) -> tuple[str, str] | None:
        for source in candidates:
            if not cover_image.is_cover_image_url(source):
                continue
            key = cloudinary_service.image_key(source)
            if key in self.blocked_keys:
                continue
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


def _repair_rejected_covers(
    database: Database,
    mirrors: _ImageMirrors,
    *,
    rejected_keys: set[str],
    can_preview: bool,
) -> tuple[int, int]:
    """Replace stored non-cover banners/emojis with real covers, or delete the story."""
    if not rejected_keys:
        return 0, 0
    collection = database[db_module.NEWS]
    affected = list(
        collection.find(
            {"external": True, "image_source_key": {"$in": sorted(rejected_keys)}},
            {"_id": 1, "id": 1, "title": 1, "summary": 1, "source_url": 1, "image_source_key": 1},
        )
    )
    if not affected:
        return 0, 0

    repaired = 0
    deleted = 0
    bad_keys_to_destroy: set[str] = set()
    for doc in affected:
        old_key = doc.get("image_source_key")
        if isinstance(old_key, str) and old_key:
            bad_keys_to_destroy.add(old_key)
        source_url = http_url(doc.get("source_url"))
        hosted = None
        new_description = None
        if can_preview and source_url:
            preview = fetch_preview(source_url)
            new_description = preview.get("description")
            candidate = http_url(preview.get("image"))
            if candidate and cover_image.is_cover_image_url(candidate):
                candidate_key = cloudinary_service.image_key(candidate)
                if candidate_key not in rejected_keys:
                    hosted = mirrors.get([candidate])

        if hosted:
            image_url, image_key = hosted
            now = utcnow()
            updates: dict[str, Any] = {
                "image": image_url,
                "image_source_key": image_key,
                "updated_at": now,
            }
            existing_summary = str(doc.get("summary") or "")
            if new_description and len(existing_summary) < settings.news_excerpt_min_summary:
                updates["summary"] = new_description
            collection.update_one({"_id": doc["_id"]}, {"$set": updates})
            updated_doc = collection.find_one({"_id": doc["_id"]})
            if updated_doc is not None:
                collection.update_one({"_id": doc["_id"]}, {"$set": feed_rank.annotate(updated_doc, now=now)})
            repaired += 1
        else:
            collection.delete_one({"_id": doc["_id"]})
            if doc.get("id"):
                database[db_module.COMMENTS].delete_many({"target_type": "news", "target_id": doc["id"]})
            deleted += 1

    target_folder = f"{settings.cloudinary_folder}/news".strip("/")
    for bad_key in bad_keys_to_destroy:
        if collection.count_documents({"image_source_key": bad_key}) == 0:
            cloudinary_service.destroy(f"{target_folder}/{bad_key}")

    return repaired, deleted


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
    rejected_keys = set(cover_image.KNOWN_BAD_IMAGE_KEYS)
    status = "ok"
    if not mirror:
        status = "mirroring_disabled"
    elif not cloudinary_service.is_configured():
        status = "cloudinary_unavailable"
        mirrors.last_error = "Set CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and CLOUDINARY_API_SECRET."
    else:
        entries = collect_entries(feeds=urls)
        for item in entries:
            for rejected_url in item.rejected_images:
                rejected_keys.add(cloudinary_service.image_key(rejected_url))
        mirrors.blocked_keys.update(rejected_keys)

    counts: Counter[str] = Counter()
    cutoff = external_retention_cutoff(started)
    can_preview = settings.news_fetch_excerpts and settings.news_excerpt_max > 0
    repaired = 0
    removed_corrupted = 0
    if status == "ok":
        try:
            repaired, removed_corrupted = _repair_rejected_covers(
                database,
                mirrors,
                rejected_keys=rejected_keys,
                can_preview=can_preview,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to repair previously stored non-cover images")
    summary_budget = max(0, settings.news_excerpt_max) if can_preview else 0
    for entry in sorted(entries, key=lambda item: not item.image):
        try:
            if entry.published_at and entry.published_at < cutoff:
                counts["expired"] += 1
                continue
            if entry_exists(database, entry):
                counts["duplicates"] += 1
                continue

            candidates = entry.image_urls()[:_MAX_FEED_IMAGES]
            short_summary = len(entry.summary) < settings.news_excerpt_min_summary
            hosted = None
            preview_image = None
            preview_fetched = False

            # When the RSS item lacks a full-size media attachment (no RSS cover,
            # only inline HTML body images, or only a tiny <480px thumbnail),
            # check the article's OpenGraph cover first so we mirror the actual
            # story hero image rather than a body graphic or blurry thumbnail.
            if can_preview and (not candidates or entry.prefer_preview_image):
                preview_fetched = True
                if short_summary and summary_budget > 0:
                    summary_budget -= 1
                preview = fetch_preview(entry.link)
                description = preview["description"] if short_summary else None
                if description:
                    entry.summary = description
                candidate_preview = http_url(preview["image"])
                if candidate_preview and cover_image.is_cover_image_url(candidate_preview):
                    preview_image = candidate_preview
                    hosted = mirrors.get([preview_image])
                counts["enriched"] += bool(description or preview_image)

            if not hosted and candidates:
                remaining = [url for url in candidates if url != preview_image]
                hosted = mirrors.get(remaining)

            if not preview_fetched and can_preview and (not hosted or (short_summary and summary_budget > 0)):
                if hosted and short_summary:
                    summary_budget -= 1
                preview = fetch_preview(entry.link)
                description = preview["description"] if short_summary else None
                if description:
                    entry.summary = description
                if not hosted:
                    candidate_preview = http_url(preview["image"])
                    if (
                        candidate_preview
                        and cover_image.is_cover_image_url(candidate_preview)
                        and candidate_preview not in candidates
                    ):
                        preview_image = candidate_preview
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
        "repaired": repaired,
        "removed_corrupted": removed_corrupted,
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
