from __future__ import annotations

from typing import Any

from botocore.exceptions import ClientError

from app.infrastructure.storage.mongo import Document
from app.infrastructure.storage.s3 import StorageObjectNotFoundError

from .repository import INGESTION_BATCHES_COLLECTION, find_cleanup_candidates, mark_batch_cleaned
from .documents import build_audit_image_key


def _delete_media(storage: Any, bucket: str | None, key: str | None) -> None:
    if not bucket or not key:
        return
    try:
        storage.delete_object(bucket, key)
    except StorageObjectNotFoundError:
        return
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code in {"404", "NoSuchKey", "NotFound"}:
            return
        raise


async def cleanup_batch_media(database: Any, storage: Any, batch: Document) -> None:
    """Delete all temporary source images and item crops for a batch.

    Permanent audit images referenced by a Problem are protected: a copy is
    only deleted when no problem (including a soft-deleted one) references
    it, so abandoned pending copies from failed admissions are removed while
    admitted provenance survives. Item crops referenced as a Problem's
    ``sourceImage`` survive the same way. Missing objects are ignored so the
    cleanup remains idempotent.
    """
    for image in batch.get("images", []):
        source_image = image.get("sourceImage") or {}
        _delete_media(storage, source_image.get("bucket"), source_image.get("objectKey"))

    for item in batch.get("items", []):
        crop = item.get("crop") or {}
        # A crop can be the source image of a saved Problem (including a
        # soft-deleted one that can be restored): delete it only when no
        # problem references it (#726 review).
        crop_owned = (
            bool(crop.get("objectKey"))
            and await database["problems"].count_documents(
                {"sourceImage.objectKey": crop["objectKey"]}
            )
            > 0
        )
        if not crop_owned:
            _delete_media(storage, crop.get("bucket"), crop.get("objectKey"))
        if not crop.get("bucket") or not (item.get("variation") or {}).get("original"):
            continue
        audit_key = build_audit_image_key(
            batch.get("userId"),
            batch["_id"],
            item["itemId"],
            crop.get("contentType"),
        )
        referenced = await database["problems"].count_documents(
            {"variation.original.auditImage.objectKey": audit_key}
        )
        if referenced == 0:
            _delete_media(storage, crop.get("bucket"), audit_key)


async def run_batch_cleanup(
    database: Any,
    storage: Any,
    *,
    now: Any | None = None,
) -> int:
    """Find and clean expired/completed batches. Returns number cleaned."""
    candidates = await find_cleanup_candidates(database, now=now)
    cleaned = 0
    for batch in candidates:
        await cleanup_batch_media(database, storage, batch)
        await mark_batch_cleaned(database, batch["_id"], now=now)
        cleaned += 1
    return cleaned


__all__ = [
    "INGESTION_BATCHES_COLLECTION",
    "cleanup_batch_media",
    "find_cleanup_candidates",
    "run_batch_cleanup",
]
