"""Repair or delete stored news stories that carry non-cover banners or emojis.

Scans every story in ``simplyutd.news``:
1. Flags stories whose ``image_source_key`` or ``image`` matches known promo
   banners / emojis, fails URL cover checks, or resolves to non-cover pixel
   dimensions (e.g. 72x72 WordPress emojis or 1600x400 social-follow QR strips).
2. Fetches each affected story's publisher page OpenGraph/Twitter hero cover,
   validates and mirrors it to Cloudinary, and updates the MongoDB document.
3. Deletes any affected story whose real cover image cannot be fetched or fails
   cover validation, then removes the bad image assets from Cloudinary.

Usage (with MONGO_URI and CLOUDINARY_* set in backend/.env or the environment):
    python repair_news_images.py
"""
from __future__ import annotations

import struct
import sys
from typing import Any

import httpx

from app import db as db_module
from app.config import settings
from app.services import cloudinary_service, cover_image, feed_rank
from app.services.excerpt import fetch_preview
from app.utils import http_url, utcnow


def _probe_dimensions(url: str) -> tuple[int, int] | None:
    """Read PNG/JPEG/WebP dimensions from the first 32 KiB of an image URL."""
    try:
        response = httpx.get(
            url,
            headers={"Range": "bytes=0-32767"},
            timeout=15.0,
            follow_redirects=True,
        )
        if response.status_code >= 400:
            return (0, 0)
        data = response.content
    except Exception:  # noqa: BLE001
        return None

    # PNG
    if data[:8] == bytes.fromhex("89504e470d0a1a0a") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)

    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        width, height = struct.unpack("<HH", data[6:10])
        return int(width), int(height)

    # WebP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8 " and len(data) >= 30:
            width, height = struct.unpack("<HH", data[26:30])
            return int(width & 0x3FFF), int(height & 0x3FFF)
        if chunk == b"VP8L" and len(data) >= 25:
            bits = struct.unpack("<I", data[21:25])[0]
            return int((bits & 0x3FFF) + 1), int(((bits >> 14) & 0x3FFF) + 1)
        if chunk == b"VP8X" and len(data) >= 30:
            width = int.from_bytes(data[24:27], "little") + 1
            height = int.from_bytes(data[27:30], "little") + 1
            return width, height

    # JPEG
    if data[:2] == b"\xff\xd8":
        idx = 2
        sof_markers = {
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        }
        while idx < len(data) - 9:
            if data[idx] != 0xFF:
                idx += 1
                continue
            marker = data[idx + 1]
            if marker == 0xFF:
                idx += 1
                continue
            if marker in sof_markers:
                height, width = struct.unpack(">HH", data[idx + 5 : idx + 9])
                return int(width), int(height)
            if marker in (0xD8, 0xD9):
                idx += 2
            else:
                seg_len = struct.unpack(">H", data[idx + 2 : idx + 4])[0]
                idx += 2 + seg_len
    return None


def repair_database(*, dry_run: bool = False) -> dict[str, int]:
    if not dry_run and not cloudinary_service.is_configured():
        raise RuntimeError(
            "Cloudinary is not configured. Set CLOUDINARY_CLOUD_NAME, "
            "CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET."
        )
    if settings.use_mongomock:
        raise RuntimeError("USE_MONGOMOCK=true; refuse to run live repair against mongomock.")

    database = db_module.connect()
    collection = database[db_module.NEWS]
    docs = list(collection.find({}))
    mode_label = "DRY RUN" if dry_run else "APPLY"
    print(f"[{mode_label}] Scanning {len(docs)} total documents in {settings.mongo_db}.{db_module.NEWS}...")

    bad_keys = set(cover_image.KNOWN_BAD_IMAGE_KEYS)
    checked_urls: dict[str, bool] = {}
    affected: list[dict[str, Any]] = []

    for doc in docs:
        image = http_url(doc.get("image"))
        key = str(doc.get("image_source_key") or "").strip()
        is_bad = False

        if not image or not image.lower().startswith("https://"):
            is_bad = True
        elif key and key in bad_keys:
            is_bad = True
        elif any(bad_hash in image for bad_hash in bad_keys):
            is_bad = True
        elif not cover_image.is_cover_image_url(image):
            is_bad = True
        else:
            if image not in checked_urls:
                dims = _probe_dimensions(image)
                if dims is not None:
                    checked_urls[image] = cover_image.is_valid_cover_dimensions(dims[0], dims[1])
                else:
                    checked_urls[image] = True
            if not checked_urls[image]:
                is_bad = True
                if key:
                    bad_keys.add(key)

        if is_bad:
            affected.append(doc)
            if key:
                bad_keys.add(key)

    print(f"Identified {len(affected)} stories with missing, emoji, or promo-banner images.")

    mirror_cache: dict[str, str | None] = {}
    repaired = 0
    deleted = 0
    uploaded = 0
    keys_to_destroy: set[str] = set()

    for idx, doc in enumerate(affected, 1):
        old_key = str(doc.get("image_source_key") or "").strip()
        if old_key:
            keys_to_destroy.add(old_key)
        old_image = str(doc.get("image") or "")
        for known in bad_keys:
            if known in old_image:
                keys_to_destroy.add(known)

        source_url = http_url(doc.get("source_url"))
        new_image_url: str | None = None
        new_image_key: str | None = None
        new_description: str | None = None

        if source_url:
            preview = fetch_preview(source_url)
            new_description = preview.get("description")
            candidate = http_url(preview.get("image"))
            if candidate and cover_image.is_cover_image_url(candidate):
                candidate_key = cloudinary_service.image_key(candidate)
                if candidate_key not in bad_keys:
                    if dry_run:
                        new_image_url = candidate
                        new_image_key = candidate_key
                    else:
                        if candidate_key not in mirror_cache:
                            existing = collection.find_one(
                                {
                                    "image_source_key": candidate_key,
                                    "_id": {"$nin": [d["_id"] for d in affected]},
                                },
                                {"image": 1},
                            )
                            stored = http_url(existing.get("image")) if existing else None
                            if not stored or not stored.lower().startswith("https://"):
                                stored = cloudinary_service.upload_remote(candidate)
                                if stored:
                                    uploaded += 1
                            mirror_cache[candidate_key] = stored
                        if mirror_cache[candidate_key]:
                            new_image_url = mirror_cache[candidate_key]
                            new_image_key = candidate_key

        title_short = str(doc.get("title") or "")[:65]
        if new_image_url and new_image_key:
            if not dry_run:
                now = utcnow()
                updates: dict[str, Any] = {
                    "image": new_image_url,
                    "image_source_key": new_image_key,
                    "updated_at": now,
                }
                existing_summary = str(doc.get("summary") or "")
                if new_description and len(existing_summary) < settings.news_excerpt_min_summary:
                    updates["summary"] = new_description
                collection.update_one({"_id": doc["_id"]}, {"$set": updates})
                refreshed = collection.find_one({"_id": doc["_id"]})
                if refreshed is not None:
                    collection.update_one(
                        {"_id": doc["_id"]},
                        {"$set": feed_rank.annotate(refreshed, now=now)},
                    )
            repaired += 1
            verb = "WOULD REPAIR" if dry_run else "REPAIRED"
            print(f"[{idx}/{len(affected)}] {verb}: {title_short}")
        else:
            if not dry_run:
                collection.delete_one({"_id": doc["_id"]})
                if doc.get("id"):
                    database[db_module.COMMENTS].delete_many(
                        {"target_type": "news", "target_id": doc["id"]}
                    )
            deleted += 1
            verb = "WOULD DELETE" if dry_run else "DELETED (no valid cover)"
            print(f"[{idx}/{len(affected)}] {verb}: {title_short}")

    target_folder = f"{settings.cloudinary_folder}/news".strip("/")
    destroyed = 0
    if not dry_run:
        for bad_key in sorted(keys_to_destroy):
            if collection.count_documents({"image_source_key": bad_key}) == 0:
                if cloudinary_service.destroy(f"{target_folder}/{bad_key}"):
                    destroyed += 1
    else:
        destroyed = len(keys_to_destroy)

    remaining = len(docs) - deleted if dry_run else collection.count_documents({})
    result = {
        "dry_run": int(dry_run),
        "scanned": len(docs),
        "affected": len(affected),
        "repaired": repaired,
        "deleted": deleted,
        "uploaded": uploaded,
        "destroyed_assets": destroyed,
        "remaining": remaining,
    }
    print("Repair complete:", result)
    return result


if __name__ == "__main__":
    is_dry_run = "--dry-run" in sys.argv
    try:
        repair_database(dry_run=is_dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
