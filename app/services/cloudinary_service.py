"""Cloudinary storage for uploaded files and mirrored news images."""
from __future__ import annotations

import logging
import re
from hashlib import sha256
from typing import Any, BinaryIO

import cloudinary
import cloudinary.uploader
from cloudinary.utils import cloudinary_url

from ..config import settings
from ..utils import http_url, new_id
from . import cover_image

logger = logging.getLogger("simplyutd.cloudinary")

_configured = False

# Kept for diagnostics; don't expose signed URLs or credentials in the error.
_last_error: str | None = None


def is_configured() -> bool:
    return settings.cloudinary_configured


def last_error() -> str | None:
    """Why the last mirror attempt failed, if it did."""
    return _last_error


def _record_error(exc: BaseException) -> None:
    global _last_error
    message = " ".join(str(exc).split())
    for secret in (settings.cloudinary_api_key, settings.cloudinary_api_secret):
        if secret:
            message = message.replace(secret, "[redacted]")
    message = re.sub(r"https?://\S+", "[URL]", message, flags=re.IGNORECASE)
    _last_error = f"{type(exc).__name__}: {message}"[:240]


def _clear_error() -> None:
    """Reset the reported failure so it always describes the latest attempt."""
    global _last_error
    _last_error = None


def _ensure_config() -> bool:
    global _configured
    if _configured:
        return True
    if not settings.cloudinary_configured:
        return False
    cloudinary.config(
        cloud_name=settings.cloudinary_cloud_name,
        api_key=settings.cloudinary_api_key,
        api_secret=settings.cloudinary_api_secret,
        secure=True,
    )
    _configured = True
    return True


def upload_bytes(
    data: bytes,
    *,
    folder: str = "uploads",
    public_id: str | None = None,
    resource_type: str = "image",
    tags: list[str] | None = None,
) -> dict[str, Any] | None:
    """Upload raw bytes to Cloudinary. Returns the result dict or ``None``."""
    if not _ensure_config():
        logger.info("Cloudinary not configured — skipping upload of %d bytes", len(data))
        return None
    target_folder = f"{settings.cloudinary_folder}/{folder}".strip("/")
    try:
        return cloudinary.uploader.upload(
            data,
            folder=target_folder,
            public_id=public_id or new_id(),
            resource_type=resource_type,
            tags=tags,
            overwrite=False,
        )
    except Exception as exc:  # noqa: BLE001 - never let storage break a request
        _record_error(exc)
        logger.exception("Cloudinary upload failed (folder=%s)", target_folder)
        return None


def upload_fileobj(
    fileobj: BinaryIO,
    *,
    folder: str = "uploads",
    public_id: str | None = None,
    resource_type: str = "image",
    tags: list[str] | None = None,
) -> dict[str, Any] | None:
    """Upload a file-like object to Cloudinary."""
    if not _ensure_config():
        return None
    target_folder = f"{settings.cloudinary_folder}/{folder}".strip("/")
    try:
        return cloudinary.uploader.upload(
            fileobj,
            folder=target_folder,
            public_id=public_id or new_id(),
            resource_type=resource_type,
            tags=tags,
            overwrite=False,
        )
    except Exception as exc:  # noqa: BLE001
        _record_error(exc)
        logger.exception("Cloudinary file upload failed (folder=%s)", target_folder)
        return None


def image_key(url: str) -> str:
    """Stable identity for a publisher image, without storing the original URL."""
    return sha256(url.encode()).hexdigest()


def upload_remote(
    url: str, *, folder: str = "news", public_id: str | None = None
) -> str | None:
    """Copy a validated publisher cover image to Cloudinary; reject banners/icons."""
    source_url = http_url(url)
    if not source_url or not _ensure_config():
        return None
    if not cover_image.is_cover_image_url(source_url):
        _record_error(ValueError("Rejected non-cover image URL"))
        logger.info("Skipping non-cover image candidate")
        return None
    target_folder = f"{settings.cloudinary_folder}/{folder}".strip("/")
    resolved_public_id = public_id or image_key(source_url)
    try:
        result = cloudinary.uploader.upload(
            source_url,
            folder=target_folder,
            public_id=resolved_public_id,
            resource_type="image",
            type="upload",
            allowed_formats=["jpg", "jpeg", "png", "webp", "avif", "gif"],
            overwrite=False,
            timeout=20,
        )
        width = cover_image.parse_pixel_int(result.get("width"))
        height = cover_image.parse_pixel_int(result.get("height"))
        if (width is not None or height is not None) and not cover_image.is_valid_cover_dimensions(width, height):
            asset_public_id = result.get("public_id") or f"{target_folder}/{resolved_public_id}".strip("/")
            try:
                cloudinary.uploader.destroy(asset_public_id, resource_type="image", invalidate=True)
            except Exception:  # noqa: BLE001 - best-effort cleanup of rejected asset
                logger.debug("Failed to destroy rejected Cloudinary image %s", asset_public_id, exc_info=True)
            raise ValueError(f"Rejected non-cover image dimensions ({width}x{height})")
        stored_url = http_url(result.get("secure_url"))
        if not stored_url or not stored_url.lower().startswith("https://"):
            raise ValueError("Cloudinary did not return an HTTPS delivery URL")
    except Exception as exc:  # noqa: BLE001 - a publisher image or upload may be refused
        _record_error(exc)
        logger.warning("Cloudinary news image upload failed: %s", last_error())
        return None
    _clear_error()
    return stored_url


def build_url(public_id: str, **options: Any) -> str | None:
    """Build a delivery URL for an existing asset."""
    if not _ensure_config():
        return None
    url, _ = cloudinary_url(public_id, secure=True, **options)
    return url


def destroy(public_id: str, resource_type: str = "image") -> bool:
    if not _ensure_config():
        return False
    try:
        cloudinary.uploader.destroy(public_id, resource_type=resource_type)
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Cloudinary destroy failed for %s", public_id)
        return False
