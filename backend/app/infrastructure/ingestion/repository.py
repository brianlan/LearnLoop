from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, ReturnDocument

from app.domain.ingestion import BatchState, ImageState, ItemState
from app.domain.ingestion.variation import is_execution_only_failure
from app.infrastructure.config.settings import Settings
from app.infrastructure.storage.mongo import Document
from app.problem_variation import (
    GenerationInProgressError,
    IngestionMode,
    InvalidVariationStateError,
    RevisionMismatchError,
    VariationNotFoundError,
    VariationStatus,
    VARIATION_IN_FLIGHT,
    VARIANT_INGESTION_MODES,
    has_semantic_change,
)

from .documents import (
    build_batch_document,
    build_image_document,
    build_item_document,
    new_image_id,
    new_item_id,
)

INGESTION_BATCHES_COLLECTION = "ingestion_batches"

# Shared per-user claim write for single-active-batch creation (#726):
# every create transaction touches this per-user document so concurrent
# transactions conflict (even when no active batch exists yet) and
# ``with_transaction`` serializes them via its retry.
INGESTION_BATCH_OWNERS_COLLECTION = "ingestion_batch_owners"


class BatchClosedError(ValueError):
    """The owned batch exists but is no longer active (closed concurrently)."""


class BatchBusyError(RuntimeError):
    """A live submit reservation blocks closing the batch (retryable)."""


def _has_live_submit_reservation(batch: Document, now: datetime) -> bool:
    """Whether any item holds a submit reservation that is still live."""
    for item in batch.get("items", []):
        reservation = (item.get("variation") or {}).get("submitReservation")
        if not reservation:
            continue
        expires_at = reservation.get("expiresAt")
        if expires_at is None:
            continue
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at > now:
            return True
    return False

BATCH_INDEXES = [
    {
        "keys": [("userId", ASCENDING), ("status", ASCENDING), ("expiresAt", ASCENDING)],
        "name": "batch_user_status_expiry",
    },
    {
        # Newest-first active-batch resolution for /active (#726).
        "keys": [("userId", ASCENDING), ("status", ASCENDING), ("updatedAt", DESCENDING)],
        "name": "batch_user_status_updated",
    },
    {
        "keys": [("status", ASCENDING), ("expiresAt", ASCENDING)],
        "name": "batch_cleanup",
    },
    {
        "keys": [("items.itemId", ASCENDING)],
        "name": "batch_item_id",
    },
    {
        "keys": [("items.origin.batchId", ASCENDING), ("items.origin.itemId", ASCENDING)],
        "name": "batch_item_origin",
    },
]


def _now() -> datetime:
    return datetime.now(UTC)


def _collection(database: Any) -> Any:
    return database[INGESTION_BATCHES_COLLECTION]


def _owners_collection(database: Any) -> Any:
    return database[INGESTION_BATCH_OWNERS_COLLECTION]


def _object_id(value: str | ObjectId) -> ObjectId:
    return ObjectId(value) if isinstance(value, str) else value


async def _load_batch_for_update(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
) -> Document:
    batch = await _collection(database).find_one(
        {"_id": _object_id(batch_id), "userId": user_id}
    )
    if batch is None:
        raise ValueError("Batch not found")
    return batch


def is_batch_expired(batch: Document, *, now: datetime | None = None) -> bool:
    expires_at = batch.get("expiresAt")
    if not isinstance(expires_at, datetime):
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    # Inclusive cutoff: at exactly expiresAt the batch is expired for
    # admission, matching the reads' ``expiresAt > now`` filter and the
    # renewal guard's live-window predicate (#728).
    return expires_at <= (now or _now())


def _find_item(batch: Document, item_id: str) -> dict[str, Any] | None:
    for item in batch.get("items", []):
        if item.get("itemId") == item_id:
            return item
    return None


def _classify_variation_conflict(item: dict[str, Any] | None, expected_revision: int) -> None:
    """Raise the precise interactive-write conflict for a failed predicate."""
    if item is None:
        raise VariationNotFoundError("Item not found")
    if item.get("contentRevision") != expected_revision:
        raise RevisionMismatchError(
            f"expectedRevision {expected_revision} does not match item "
            f"contentRevision {item.get('contentRevision')}"
        )
    status = (item.get("variation") or {}).get("status")
    if status in [s.value for s in VARIATION_IN_FLIGHT]:
        raise GenerationInProgressError(
            f"Variation work is already in flight (status {status})"
        )
    if (item.get("variation") or {}).get("submitReservation"):
        raise InvalidVariationStateError("Item is reserved for submission")
    raise InvalidVariationStateError(f"Variation status {status} does not allow this action")


# Interactive variant-mode writes: predicate rejections are classified against
# a fresh read so handlers can return precise 409 codes.
_VARIANT_MODE_PREDICATE = {
    "ingestionMode": {"$in": [mode.value for mode in VARIANT_INGESTION_MODES]}
}

_ITEM_ACTIONABLE_PREDICATE = {
    "status": {
        "$nin": [ItemState.DELETED.value, ItemState.SUBMITTED.value]
    }
}


async def supersede_active_batches_for_user(
    database: Any,
    user_id: Any,
    *,
    closed_reason: str,
    now: datetime | None = None,
    session: Any | None = None,
) -> int:
    """Close every current active batch for a user (single-active-batch #726).

    Superseded batches become EXPIRED — not DELETED — so ``find_cleanup_candidates``
    still cleans their temporary S3 media; ``closedReason`` lets downstream
    expiration UX distinguish explicit closure from genuine inactivity expiry.
    Per-document ``update_one`` (not ``update_many``) so the ``revision`` bump
    works identically against ``FakeCollection``, which only applies ``$set``.
    """
    current = now or _now()
    superseded = 0
    query: dict[str, Any] = {
        "userId": user_id,
        "status": BatchState.ACTIVE.value,
    }
    batches = await _collection(database).find(query, session=session).to_list(length=None)
    for batch in batches:
        if _has_live_submit_reservation(batch, current):
            # An in-flight submit owns this batch: closing it now would make
            # a committed problem look unsaved. Creation aborts (retryable)
            # and the transaction rolls the partial closure back (#726).
            raise BatchBusyError("A submission is in progress; retry shortly")
        result = await _collection(database).update_one(
            {
                "_id": batch["_id"],
                "status": BatchState.ACTIVE.value,
            },
            {
                "$set": {
                    "status": BatchState.EXPIRED.value,
                    "closedReason": closed_reason,
                    "updatedAt": current,
                },
                "$inc": {"revision": 1},
            },
            session=session,
        )
        if result.matched_count == 1:
            superseded += 1
    return superseded


async def create_batch(
    database: Any,
    user_id: Any,
    settings: Settings,
    *,
    ingestion_mode: IngestionMode = IngestionMode.ORIGINAL,
    now: datetime | None = None,
    session: Any | None = None,
) -> Document:
    """Insert a new batch, superseding prior active batches.

    Pass ``session`` (from ``with_transaction``) to make supersede + insert
    atomic: a failed insert rolls the closure back, and concurrent creates
    serialize on the per-user claim write in ``INGESTION_BATCH_OWNERS_COLLECTION``
    (with_transaction retries the write-conflict loser, which then supersedes
    the winner's batch). Without a session (fakes/tests) the supersede still
    runs but is not atomic with the insert.
    """
    current = now or _now()
    ttl_seconds = settings.bulk_ingestion_batch_ttl_seconds
    batch_id = ObjectId()
    # Single active batch per user: claim + supersede + insert commit together
    # so a stale batch can never shadow the new one on reload (#726). The
    # claim lives in its own collection (different lifecycle from a batch).
    await _owners_collection(database).update_one(
        {"_id": str(user_id)},
        {"$set": {"activeBatchId": batch_id, "updatedAt": current}},
        upsert=True,
        session=session,
    )
    await supersede_active_batches_for_user(
        database,
        user_id,
        closed_reason="superseded",
        now=current,
        session=session,
    )
    document = build_batch_document(
        batch_id=batch_id,
        user_id=user_id,
        expires_at=current + timedelta(seconds=ttl_seconds),
        now=current,
        ingestion_mode=ingestion_mode.value,
    )
    await _collection(database).insert_one(document, session=session)
    return document


async def get_batch(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
) -> Document | None:
    return await _collection(database).find_one(
        {"_id": _object_id(batch_id), "userId": user_id}
    )


async def get_active_batch_for_user(
    database: Any,
    user_id: Any,
    *,
    now: datetime | None = None,
) -> Document | None:
    current = now or _now()
    return await _collection(database).find_one(
        {
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": current},
        },
        # Newest-first: legacy duplicates (pre-#726) resolve to the most
        # recently touched batch instead of natural-order oldest.
        sort=[("updatedAt", DESCENDING), ("createdAt", DESCENDING)],
    )


async def abandon_batch(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    *,
    now: datetime | None = None,
) -> Document:
    """Explicitly close one owned active batch ("Start a new batch", #726).

    Returns the updated document. Idempotent: an already-closed
    (abandoned/completed/expired) owned batch is returned unchanged; a
    missing or foreign batch raises the ``ValueError`` contract.
    """
    current = now or _now()
    collection = _collection(database)
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        if batch.get("status") != BatchState.ACTIVE.value:
            # Already closed: idempotent, returns the stored document.
            return batch
        if _has_live_submit_reservation(batch, current):
            # An in-flight submit owns this batch: closing it now would make
            # a committed problem look unsaved. Retryable busy response.
            raise BatchBusyError("A submission is in progress; retry shortly")
        updated = await collection.find_one_and_update(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                "status": BatchState.ACTIVE.value,
                **_revision_guard(batch),
            },
            {
                "$set": {
                    "status": BatchState.EXPIRED.value,
                    "closedReason": "abandoned",
                    "updatedAt": current,
                },
                "$inc": {"revision": 1},
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None:
            return updated
        # Lost race (a reserve/close bumped the revision): re-read and re-decide.
    raise RuntimeError("abandon_batch lost too many races")


# Bound for optimistic-concurrency retries (guarded read-compute-write
# mutations). Each attempt only lands on the exact document version it read,
# so a lost race re-reads and retries instead of overwriting concurrent work.
# ponytail: fixed bound; raise if a writer starves, which would indicate a bug.
_MAX_OCC_ATTEMPTS = 50


def _revision_guard(batch: Document) -> dict[str, Any]:
    """OCC predicate matching the exact document version that was read.

    ``revision`` is advanced by every writer (``$inc``), so equality on it is
    collision-safe where ``updatedAt`` equality is not: two writers that read
    the same version and write within the same millisecond cannot both match,
    because the first writer's ``$inc`` invalidates the second's filter.
    Batches created before the revision token existed have no field yet.
    """
    if "revision" in batch:
        return {"revision": batch["revision"]}
    return {"revision": {"$exists": False}}


async def add_source_image(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    source_image: dict[str, Any],
    *,
    order: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or _now()
    image_id = new_image_id()
    image_document = build_image_document(
        image_id=image_id,
        source_image=source_image,
        order=order,
        now=current,
    )

    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            # Fence against a close that raced the upload route guard (#726):
            # media must never land on a closed batch, where cleanup can
            # already have taken its snapshot.
            "status": BatchState.ACTIVE.value,
        },
        {
            "$push": {"images": image_document},
            "$set": {"updatedAt": current},
            "$inc": {"revision": 1},
        },
    )
    if result.matched_count == 0:
        batch = await _collection(database).find_one(
            {"_id": _object_id(batch_id), "userId": user_id}
        )
        if batch is None:
            raise ValueError("Batch not found")
        raise BatchClosedError("Batch is not active")
    return image_document


async def add_items_for_image(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    item_count: int,
    *,
    starting_order: int,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    current = now or _now()
    await _load_batch_for_update(database, batch_id, user_id)

    new_items: list[dict[str, Any]] = []
    for offset in range(item_count):
        item_id = new_item_id()
        item_document = build_item_document(
            item_id=item_id,
            batch_id=_object_id(batch_id),
            image_id=image_id,
            order=starting_order + offset,
            now=current,
        )
        new_items.append(item_document)

    # Atomic append + image commit: the whole invariant lands in one
    # conditional update, so a concurrent commit cannot duplicate items.
    # Terminal image states (committed/deleted) are excluded so a commit can
    # never resurrect a deleted image's items.
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {
                "$elemMatch": {
                    "imageId": image_id,
                    "status": {
                        "$nin": [
                            ImageState.COMMITTED.value,
                            ImageState.DELETED.value,
                        ]
                    },
                }
            },
        },
        {
            "$push": {"items": {"$each": new_items}},
            "$set": {
                "images.$.status": ImageState.COMMITTED.value,
                "images.$.committedAt": current,
                "images.$.updatedAt": current,
                "updatedAt": current,
            },
            "$inc": {"revision": 1},
        },
    )
    if result.matched_count == 0:
        raise ValueError("Image not found")
    return new_items


async def start_image_detection(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    lease_until: datetime,
    now: datetime,
) -> str | None:
    """Claim an image for detection and return its fresh detect token.

    Uploaded, detect-failed, or lease-expired images can be claimed; an
    image with a live detection lease stays with its owner, and terminal
    (committed/deleted) images never match. ``None`` means no claim.
    """
    await _load_batch_for_update(database, batch_id, user_id)

    detect_token = uuid4().hex
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {
                "$elemMatch": {
                    "imageId": image_id,
                    "$or": [
                        {
                            "status": {
                                "$in": [
                                    ImageState.UPLOADED.value,
                                    ImageState.DETECT_FAILED.value,
                                ]
                            }
                        },
                        {
                            # An interrupted detection whose lease elapsed (or
                            # a legacy row without one) is re-claimable (#727).
                            "status": ImageState.DETECTING.value,
                            "$or": [
                                {"detection.detectLeaseUntil": {"$lte": now}},
                                {"detection.detectLeaseUntil": {"$exists": False}},
                            ],
                        },
                    ],
                }
            },
        },
        {
            "$set": {
                "images.$.status": ImageState.DETECTING.value,
                "images.$.detection.detectToken": detect_token,
                "images.$.detection.detectLeaseUntil": lease_until,
                "images.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    if result.modified_count == 0:
        return None
    return detect_token


async def save_image_detection_success(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    subject: str,
    boxes: list[dict[str, Any]],
    model: str,
    raw_provider_response: dict[str, Any] | None,
    detect_token: str,
    now: datetime,
) -> None:
    await _load_batch_for_update(database, batch_id, user_id)

    # The result may only land on the image the detection request started
    # from: the DETECTING status plus the claim's detect token fence out a
    # delete, a commit, or a newer retry that re-claimed the image (#727).
    await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {
                "$elemMatch": {
                    "imageId": image_id,
                    "status": ImageState.DETECTING.value,
                    "detection.detectToken": detect_token,
                }
            },
        },
        {
            "$set": {
                "images.$.status": ImageState.READY.value,
                "images.$.subject": subject,
                "images.$.boxes": list(boxes),
                "images.$.detection": {
                    "model": model,
                    "rawProviderResponse": raw_provider_response,
                    "failureCode": None,
                    "failureMessage": None,
                },
                "images.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )


async def save_image_detection_failure(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    failure_code: str,
    failure_message: str,
    detect_token: str,
    now: datetime,
) -> None:
    await _load_batch_for_update(database, batch_id, user_id)

    # Same ownership rule as the success write: only the in-flight DETECTING
    # image holding this claim's token can be marked failed.
    await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {
                "$elemMatch": {
                    "imageId": image_id,
                    "status": ImageState.DETECTING.value,
                    "detection.detectToken": detect_token,
                }
            },
        },
        {
            "$set": {
                "images.$.status": ImageState.DETECT_FAILED.value,
                "images.$.detection": {
                    "model": None,
                    "rawProviderResponse": None,
                    "failureCode": failure_code,
                    "failureMessage": failure_message,
                },
                "images.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )




def is_detection_lease_valid(lease_until: Any, *, now: datetime) -> bool:
    """True while an in-flight detection lease still holds (#727).

    PyMongo decodes BSON dates as timezone-naive UTC while the fakes keep
    the stored aware value, so normalize before comparing against the
    aware clock. A missing or non-datetime lease is a legacy row that
    never holds.
    """
    if not isinstance(lease_until, datetime):
        return False
    if lease_until.tzinfo is None:
        lease_until = lease_until.replace(tzinfo=UTC)
    return lease_until > now


async def recover_stale_image_detections(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    *,
    now: datetime,
) -> int:
    """Mark lease-expired DETECTING images as retryable failures (#727).

    An image whose detection lease elapsed (or a legacy row without a lease)
    can never receive its guarded result anymore; recovering it to
    ``detect-failed`` lets reads and retries offer one-click re-detection
    instead of waiting forever. Returns the number of recovered images.
    """
    batch = await _load_batch_for_update(database, batch_id, user_id)

    recovered = 0
    for image in batch.get("images", []):
        if image.get("status") != ImageState.DETECTING.value:
            continue
        detection = image.get("detection") or {}
        lease_until = detection.get("detectLeaseUntil")
        if is_detection_lease_valid(lease_until, now=now):
            continue
        # Fence on the exact stale lease (or its absence) so a concurrent
        # re-claim with a fresh token cannot be clobbered.
        if lease_until is not None:
            lease_filter: dict[str, Any] = {"detection.detectLeaseUntil": lease_until}
        else:
            lease_filter = {"detection.detectLeaseUntil": {"$exists": False}}
        result = await _collection(database).update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                # A batch closed concurrently (e.g. superseded by Create)
                # must not be modified by a stale recovery (#727).
                "status": BatchState.ACTIVE.value,
                "images": {
                    "$elemMatch": {
                        "imageId": image["imageId"],
                        "status": ImageState.DETECTING.value,
                        **lease_filter,
                    }
                },
            },
            {
                "$set": {
                    "images.$.status": ImageState.DETECT_FAILED.value,
                    "images.$.detection": {
                        "model": None,
                        "rawProviderResponse": None,
                        "failureCode": "detection-lease-expired",
                        "failureMessage": (
                            "Detection was interrupted before it finished; run Detect again."
                        ),
                    },
                    "images.$.updatedAt": now,
                    "updatedAt": now,
                },
                "$inc": {"revision": 1},
            },
        )
        recovered += result.modified_count
    return recovered


async def extend_batch_expiry(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    *,
    now: datetime,
    ttl_seconds: float,
) -> None:
    """Slide an active batch's expiry forward on user activity (#728).

    One atomic guarded write: only an owned ACTIVE batch whose stored
    deadline is still live (``expiresAt > now``) and earlier than the
    candidate (``expiresAt < candidate``) is renewed, so out-of-order
    concurrent renewals can never shorten the deadline and an overdue row
    is never revived. Mongo compares the stored date server-side; the fake
    mirrors that with UTC-safe datetime comparisons.
    """
    candidate = now + timedelta(seconds=ttl_seconds)
    await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now, "$lt": candidate},
        },
        {"$set": {"expiresAt": candidate}},
    )


async def get_latest_expired_unfinished_batch_for_user(
    database: Any,
    user_id: Any,
    *,
    now: datetime,
) -> Document | None:
    """The user's newest non-deleted batch if it expired unfinished (#728).

    Unfinished means not ``completed`` and never closed by the user
    (``closedReason`` from #726). An ACTIVE batch that passed its
    ``expiresAt`` but has not been cleaned up yet counts as expired too.
    """
    newest = await _collection(database).find_one(
        {"userId": user_id, "status": {"$ne": BatchState.DELETED.value}},
        sort=[("updatedAt", DESCENDING), ("createdAt", DESCENDING)],
    )
    if newest is None or newest.get("closedReason") is not None:
        return None
    status = newest.get("status")
    if status == BatchState.COMPLETED.value:
        return None
    if status == BatchState.EXPIRED.value:
        return newest
    if status == BatchState.ACTIVE.value:
        expires_at = newest.get("expiresAt")
        # Normalize BSON-decoded naive UTC before the aware comparison.
        if isinstance(expires_at, datetime) and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at is not None and expires_at > now:
            return None
        return newest
    return None


async def save_image_boxes_and_subject(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    subject: str | None,
    boxes: list[dict[str, Any]],
    now: datetime,
) -> None:
    await _load_batch_for_update(database, batch_id, user_id)

    set_fields: dict[str, Any] = {
        "images.$.status": ImageState.READY.value,
        "images.$.boxes": list(boxes),
        "images.$.updatedAt": now,
        "updatedAt": now,
    }
    if subject is not None:
        set_fields["images.$.subject"] = subject

    # Box edits are legal from any non-terminal state (the API blocks only
    # committed/deleted images); the database predicate enforces the same
    # boundary so a delete that wins the race cannot be overwritten.
    await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {
                "$elemMatch": {
                    "imageId": image_id,
                    "status": {
                        "$nin": [
                            ImageState.COMMITTED.value,
                            ImageState.DELETED.value,
                        ]
                    },
                }
            },
        },
        {"$set": set_fields, "$inc": {"revision": 1}},
    )


async def delete_batch_image(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    now: datetime,
) -> None:
    await _load_batch_for_update(database, batch_id, user_id)

    # Image + all of its items in one atomic update (array-filtered items).
    await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "images": {"$elemMatch": {"imageId": image_id}},
        },
        {
            "$set": {
                "images.$.status": ImageState.DELETED.value,
                "images.$.updatedAt": now,
                "items.$[item].status": ItemState.DELETED.value,
                "items.$[item].updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
        array_filters=[{"item.imageId": image_id}],
    )


async def commit_image_boxes(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    image_id: str,
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    collection = _collection(database)
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)

        target_image = None
        for image in batch.get("images", []):
            if image.get("imageId") == image_id:
                target_image = image
                break
        if target_image is None:
            raise ValueError("Image not found")

        if target_image["status"] == ImageState.COMMITTED.value:
            return [
                item for item in batch.get("items", [])
                if item.get("imageId") == image_id and item.get("status") != ItemState.DELETED.value
            ]
        if target_image["status"] != ImageState.READY.value:
            # The API only commits ready images; reject deleted (or otherwise
            # not-yet-ready) images instead of resurrecting deleted content.
            raise ValueError("Image not found")

        existing_items = [
            item for item in batch.get("items", [])
            if item.get("status") != ItemState.DELETED.value
        ]
        next_order = max((item["order"] for item in existing_items), default=-1) + 1

        new_items: list[dict[str, Any]] = []
        for offset, box in enumerate(target_image.get("boxes", [])):
            item_id = new_item_id()
            item_document = build_item_document(
                item_id=item_id,
                batch_id=batch["_id"],
                image_id=image_id,
                order=next_order + offset,
                now=now,
                box=box,
            )
            new_items.append(item_document)

        # Guarded append: the update only lands on the exact document version
        # that was read (revision equality), so two concurrent commits cannot
        # duplicate items or orders; the loser re-reads and retries. Requiring
        # the READY pre-commit state in the database predicate means a delete
        # that won the race can never be overwritten back to committed.
        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                **_revision_guard(batch),
                "images": {
                    "$elemMatch": {
                        "imageId": image_id,
                        "status": ImageState.READY.value,
                    }
                },
            },
            {
                "$push": {"items": {"$each": new_items}},
                "$set": {
                    "images.$.status": ImageState.COMMITTED.value,
                    "images.$.committedAt": now,
                    "images.$.updatedAt": now,
                    "updatedAt": now,
                },
                "$inc": {"revision": 1},
            },
        )
        if result.matched_count == 1:
            return new_items
    raise RuntimeError("commit_image_boxes lost too many concurrent races")


async def claim_item(
    database: Any,
    batch_id: str | ObjectId,
    item_id: str,
    user_id: Any,
    *,
    lease_timeout_seconds: int,
    now: datetime,
) -> dict[str, Any] | None:
    """Atomically claim an item for extraction. Returns the updated item or None."""
    lease_until = now + timedelta(seconds=lease_timeout_seconds)
    result = await _collection(database).find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": {"$in": [ItemState.QUEUED.value, ItemState.EXTRACTING.value]},
                    # Items with variant workflow state are never re-extracted:
                    # a confirmed variant source must never be overwritten by
                    # a new extraction result (missing variation matches null).
                    "variation.status": {
                        "$in": [None, VariationStatus.NOT_REQUESTED.value]
                    },
                    "$or": [
                        {"leaseUntil": None},
                        {"leaseUntil": {"$lte": now}},
                    ],
                }
            },
        },
        {
            "$set": {
                "items.$.status": ItemState.EXTRACTING.value,
                "items.$.leaseUntil": lease_until,
                "items.$.updatedAt": now,
                "items.$.extraction.requestStartedAt": now,
                "updatedAt": now,
            },
            "$inc": {"items.$.retryCount": 1, "revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if result is None:
        return None
    for item in result.get("items", []):
        if item.get("itemId") == item_id:
            return item
    return None


async def save_item_extraction_success(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    crop: dict[str, Any],
    draft: dict[str, Any],
    extraction: dict[str, Any],
    lease_until: datetime | None,
    now: datetime,
) -> bool:
    """Persist an extraction result only if the caller still owns the lease.

    Returns True when the write landed. A False return is a definite
    rejection — the batch was closed or deleted, the item was deleted or
    re-claimed with a new lease, or a confirmed variant superseded it —
    and the caller must discard its stale result.
    """
    await _load_batch_for_update(database, batch_id, user_id)

    result = await _collection(database).find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            # Fence against a close+cleanup that raced the in-flight
            # extraction: media must not land on a closed batch whose cleanup
            # snapshot already ran (#726).
            "status": BatchState.ACTIVE.value,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": ItemState.EXTRACTING.value,
                    # Same variant-source protection as the claim: a generate
                    # confirmed between claim and completion wins; the stale
                    # extraction result is discarded instead of overwriting
                    # the confirmed source.
                    "variation.status": {
                        "$in": [None, VariationStatus.NOT_REQUESTED.value]
                    },
                    "leaseUntil": lease_until,
                }
            },
        },
        {
            "$set": {
                "items.$.status": ItemState.READY.value,
                "items.$.crop": crop,
                "items.$.draft": draft,
                "items.$.extraction": extraction,
                "items.$.leaseUntil": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    if result is not None:
        return True
    # A non-match is a definite rejection (closed batch, lost lease, or a
    # confirmed variant): the caller drops its attempt-specific crop either
    # way, so no read is spent distinguishing them (#726 review).
    return False


async def save_item_extraction_failure(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    extraction: dict[str, Any],
    lease_until: datetime | None,
    now: datetime,
) -> bool:
    """Persist an extraction failure only if the caller still owns the lease."""
    await _load_batch_for_update(database, batch_id, user_id)

    result = await _collection(database).find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": ItemState.EXTRACTING.value,
                    "leaseUntil": lease_until,
                }
            },
        },
        {
            "$set": {
                "items.$.status": ItemState.FAILED.value,
                "items.$.extraction": extraction,
                "items.$.leaseUntil": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    return result is not None


async def reset_item_for_retry(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    now: datetime,
) -> bool:
    collection = _collection(database)
    batch = await _load_batch_for_update(database, batch_id, user_id)
    item = _find_item(batch, item_id)
    if item is None:
        return False

    # A confirmed variant source is never re-extracted: a submit-failed
    # variant item returns straight to ready so the submit can be retried
    # without clobbering the confirmed draft/variation data.
    variation = item.get("variation") or {}
    if variation.get("original"):
        result = await collection.find_one_and_update(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                "items": {
                    "$elemMatch": {
                        "itemId": item_id,
                        "status": ItemState.SUBMIT_FAILED.value,
                    }
                },
            },
            {
                "$set": {
                    "items.$.status": ItemState.READY.value,
                    "items.$.leaseUntil": None,
                    "items.$.updatedAt": now,
                    "updatedAt": now,
                },
                "$inc": {"revision": 1},
            },
        )
        return result is not None
    return await _reset_item_for_retry_unclaimed(
        collection, batch_id, user_id, item, now=now
    )


async def _reset_item_for_retry_unclaimed(
    collection: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item: dict[str, Any],
    *,
    now: datetime,
) -> bool:
    result = await collection.find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "items": {
                "$elemMatch": {
                    "itemId": item["itemId"],
                    "$or": [
                        {"status": ItemState.FAILED.value},
                        {"status": ItemState.SUBMIT_FAILED.value},
                        {"status": ItemState.EXTRACTING.value, "leaseUntil": {"$lte": now}},
                    ],
                }
            },
        },
        {
            "$set": {
                "items.$.status": ItemState.QUEUED.value,
                "items.$.leaseUntil": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    return result is not None


async def update_item_draft(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    draft_update: dict[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    await _load_batch_for_update(database, batch_id, user_id)

    set_fields: dict[str, Any] = {
        "items.$.updatedAt": now,
        "updatedAt": now,
    }
    allowed = {"text", "problemType", "graphDsl", "correctAnswer", "tags", "subject"}
    for key in allowed:
        if key in draft_update:
            set_fields[f"items.$.draft.{key}"] = draft_update[key]

    result = await _collection(database).find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "items": {"$elemMatch": {"itemId": item_id}},
        },
        {"$set": set_fields, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if result is None:
        return None
    for item in result.get("items", []):
        if item.get("itemId") == item_id:
            return item
    return None


def _batch_complete_after_deletion(batch: Document, deleted_item_id: str) -> bool:
    """Whether deleting ``deleted_item_id`` leaves an active batch with no work.

    No pending images may remain, >=1 item must be submitted, and every other
    item must be submitted or deleted. Batches with 0 submitted items stay
    active so ``undo_item_deletion`` keeps working (the wizard closes them
    via /abandon instead).
    """
    if any(
        image.get("status") not in {ImageState.COMMITTED.value, ImageState.DELETED.value}
        for image in batch.get("images", [])
    ):
        return False
    has_submitted = False
    all_done = True
    for item in batch.get("items", []):
        if item.get("itemId") == deleted_item_id:
            continue  # the item being deleted in this same write
        status = item.get("status")
        if status == ItemState.DELETED.value:
            continue
        if status == ItemState.SUBMITTED.value:
            has_submitted = True
        else:
            all_done = False
    return has_submitted and all_done


async def mark_item_deleted(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    now: datetime,
) -> bool:
    """Delete one item, completing the batch in the same write when no work remains.

    One revision-guarded write sets the item's deletion and the optional
    batch completion together, so the deletion can never land with the batch
    stuck active (#726). Returns True for already-deleted/submitted items;
    False when the item is missing, in a live submit reservation, or not in
    a deletable state.
    """
    collection = _collection(database)
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        item = _find_item(batch, item_id)
        if item is None:
            return False
        status = item.get("status")
        if status in {ItemState.DELETED.value, ItemState.SUBMITTED.value}:
            return True
        if status not in {
            ItemState.QUEUED.value,
            ItemState.EXTRACTING.value,
            ItemState.READY.value,
            ItemState.FAILED.value,
            ItemState.SUBMIT_FAILED.value,
        }:
            return False
        # ponytail: enumerated states; extend here when ItemState gains members.

        # A live submit reservation owns the item: deleting it mid-submit would
        # strand the problem creation that reservation is about to commit (the
        # ownership guard would pass, then deletion wins before the insert).
        # Expired reservations belong to crashed submits and do not block.
        reservation = (item.get("variation") or {}).get("submitReservation")
        if reservation and reservation.get("expiresAt") is not None:
            expires_at = reservation["expiresAt"]
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at > now:
                return False

        set_fields: dict[str, Any] = {
            "items.$.previousStatus": status,
            "items.$.status": ItemState.DELETED.value,
            "items.$.deletedAt": now,
            "items.$.updatedAt": now,
            "updatedAt": now,
        }
        if batch.get("status") == BatchState.ACTIVE.value and _batch_complete_after_deletion(
            batch, item_id
        ):
            set_fields["status"] = BatchState.COMPLETED.value

        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                **_revision_guard(batch),
                "items": {
                    "$elemMatch": {
                        "itemId": item_id,
                        "status": status,
                    }
                },
            },
            {
                "$set": set_fields,
                "$inc": {"revision": 1},
            },
        )
        if result.matched_count == 1:
            return True
        # Lost race: another writer changed the batch; re-read and re-decide.
    raise RuntimeError("mark_item_deleted lost too many races")


async def undo_item_deletion(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    now: datetime,
) -> bool:
    batch = await _load_batch_for_update(database, batch_id, user_id)

    item = next(
        (i for i in batch.get("items", []) if i.get("itemId") == item_id),
        None,
    )
    if item is None or item.get("status") != ItemState.DELETED.value:
        return False
    previous_status = item.get("previousStatus")
    if previous_status is None:
        return False

    # Undo restores still-current variation data and requeues canceled
    # in-flight work. The claim token is always cleared, so a pre-delete
    # worker claim can never land its result on the restored item.
    variation = dict(item.get("variation") or {})
    set_fields: dict[str, Any] = {
        "items.$.status": previous_status,
        "items.$.updatedAt": now,
        "updatedAt": now,
    }
    if variation.get("status") in [
        VariationStatus.QUEUED.value,
        VariationStatus.GENERATING.value,
        VariationStatus.VALIDATING.value,
    ]:
        variation["status"] = VariationStatus.QUEUED.value
        variation["claimToken"] = None
        variation["leaseUntil"] = None
        set_fields["items.$.variation"] = variation

    result = await _collection(database).find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            # Require active status in the write: an undo that raced past the
            # route guard must not restore work into a completed batch (#726).
            "status": BatchState.ACTIVE.value,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": ItemState.DELETED.value,
                    "previousStatus": previous_status,
                }
            },
        },
        {
            "$set": set_fields,
            "$unset": {
                "items.$.previousStatus": "",
                "items.$.deletedAt": "",
            },
            "$inc": {"revision": 1},
        },
    )
    return result is not None


# How long an original-submit reservation blocks Generate. ponytail: fixed
# window; a live submit renews it around problem creation (see
# ``renew_submit_reservation``), so expiry only reclaims reservations from
# crashed/dead submit requests.
_SUBMIT_RESERVATION_TIMEOUT = timedelta(minutes=10)


async def reserve_items_for_original_submit(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_ids: list[str],
    *,
    now: datetime,
) -> tuple[str, list[str]]:
    """Atomically reserve still-eligible original-submit items.

    Closes the Generate-vs-submit side-effect race: only items that are
    still ready, non-deleted and variant-free get a reservation, Generate
    refuses reserved items, and the submit completion only lands on items
    holding this token. Reservations expire (crashed submit request) and
    are then reclaimable.
    """
    token = str(uuid4())
    reservation = {"token": token, "expiresAt": now + _SUBMIT_RESERVATION_TIMEOUT}
    reserved: list[str] = []
    for item_id in item_ids:
        result = await _collection(database).update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                "status": BatchState.ACTIVE.value,
                "items": {
                    "$elemMatch": {
                        "itemId": item_id,
                        "status": ItemState.READY.value,
                        "variation.original": {"$in": [None]},
                        "variation.status": {
                            "$in": [None, VariationStatus.NOT_REQUESTED.value]
                        },
                        "$or": [
                            {"variation.submitReservation": {"$in": [None]}},
                            {"variation.submitReservation.expiresAt": {"$lte": now}},
                        ],
                    }
                },
            },
            {
                "$set": {
                    "items.$.variation.submitReservation": reservation,
                    "items.$.updatedAt": now,
                    "updatedAt": now,
                },
                "$inc": {"revision": 1},
            },
        )
        if result.matched_count == 1:
            reserved.append(item_id)
    return token, reserved


async def renew_submit_reservation(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    token: str,
    now: datetime,
) -> bool:
    """Extend one item's submit reservation while its side effect runs.

    Ownership requires a live reservation: once the deadline passes the
    former owner cannot revive it (Generate reclaims the item), so a submit
    must renew strictly inside the window — its heartbeat does. Problem
    creation can outlive a single window, so the submit proves ownership
    and extends the deadline immediately before and after creating the
    original problem, and creation itself re-proves ownership right before
    its irreversible insert. Losing any proof fails the submit closed.
    """
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now},
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": {"$ne": ItemState.DELETED.value},
                    "variation.submitReservation.token": token,
                    "variation.submitReservation.expiresAt": {"$gt": now},
                }
            },
        },
        {
            "$set": {
                "items.$.variation.submitReservation.expiresAt": (
                    now + _SUBMIT_RESERVATION_TIMEOUT
                ),
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    return result.matched_count == 1


async def submit_items_and_complete_batch(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    *,
    item_results: list[dict[str, Any]],
    reservation_token: str,
    now: datetime,
) -> Document | None:
    """Persist per-item submit outcomes and mark the batch completed if appropriate.

    Results only land on items this submit reserved (matching token, still
    non-variant): a variant confirmed after the reservation expired can
    never be recorded as an original submission. Reserved items without a
    result keep their status and just drop the reservation.

    The batch is marked ``completed`` when every non-deleted item has status
    ``submitted``. Items in other states (including ``submit-failed``) keep the
    batch active so they can be retried or deleted.
    """
    collection = _collection(database)
    result_by_item = {result["itemId"]: result for result in item_results}

    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        if batch.get("status") != BatchState.ACTIVE.value:
            # Terminal batch (a raced close after the reservation expired):
            # respect it — never overwrite outcomes into a closed batch nor
            # flip its status (#726).
            return batch

        items = [dict(item) for item in batch.get("items", [])]
        for item in items:
            variation = item.get("variation") or {}
            reservation = variation.get("submitReservation")
            if not reservation or reservation.get("token") != reservation_token:
                continue
            # This submit owns the reservation: release it either way.
            if isinstance(item.get("variation"), dict):
                item["variation"]["submitReservation"] = None
            result = result_by_item.get(item.get("itemId"))
            if result is None:
                # Reserved but never processed (crash window): keep status.
                continue
            if item.get("status") == ItemState.DELETED.value:
                # Deletion won the race (possibly between this OCC retry's
                # read and the first, rejected attempt): a stale submit
                # result must not resurrect the deleted item.
                continue
            if variation.get("original") or variation.get("status") not in (
                None,
                "not-requested",
            ):
                # A variant was confirmed after the reservation expired:
                # an original submission can never be recorded for it.
                continue
            item["status"] = result["status"]
            item["submit"] = result["submit"]
            item["updatedAt"] = now

        all_submitted = True
        has_submitted = False
        for item in items:
            status = item.get("status")
            if status == ItemState.DELETED.value:
                continue
            if status == ItemState.SUBMITTED.value:
                has_submitted = True
            else:
                all_submitted = False

        update: dict[str, Any] = {"items": items, "updatedAt": now}
        if all_submitted and has_submitted:
            update["status"] = BatchState.COMPLETED.value

        # Guarded write: outcomes + completion only land on the exact version
        # that was read (revision equality), so concurrent item work is never
        # overwritten — even when both writes carry the same millisecond.
        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                **_revision_guard(batch),
            },
            {"$set": update, "$inc": {"revision": 1}},
        )
        if result.matched_count == 1:
            return await collection.find_one(
                {"_id": _object_id(batch_id), "userId": user_id}
            )
    raise RuntimeError("submit_items_and_complete_batch lost too many concurrent races")


async def record_variant_item_submission(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    problem_id: ObjectId,
    now: datetime,
    session: Any = None,
) -> bool:
    """Mark one variant item submitted inside the caller's transaction.

    Must run in the same Mongo transaction (same ``session``) that inserted
    the admitted Problem, so the problem and the item record commit or roll
    back together. The write requires the item to still be ``READY``; a
    concurrent admission or invalidation makes it match nothing and the
    transaction's snapshot-consistent re-read has already handled that case.
    """
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "status": ItemState.READY.value,
                }
            },
        },
        {
            "$set": {
                "items.$.status": ItemState.SUBMITTED.value,
                "items.$.submit": {
                    "submittedProblemId": str(problem_id),
                    "success": True,
                    "failureCode": None,
                    "failureMessage": None,
                },
                "items.$.variation.submitReservation": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
        session=session,
    )
    return result.matched_count == 1


async def complete_variant_batch_if_all_submitted(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    *,
    now: datetime,
) -> bool:
    """Mark a variant-mode batch completed when every non-deleted item is submitted.

    Variant submit outcomes are written per item (each in its own
    transaction), so completion is a separate guarded read-compute-write:
    only the exact version read is updated, and a failed/never-requested
    item keeps the batch active for retry.
    """
    collection = _collection(database)
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        if batch.get("status") != BatchState.ACTIVE.value:
            # Terminal batch — completed by a concurrent submit after this
            # caller's item committed (idempotent success), or expired/
            # abandoned/deleted by a raced close (the item record already
            # committed). Respect it: never overwrite the status or spin the
            # retry loop on it (#726).
            return True
        all_submitted = True
        has_submitted = False
        for item in batch.get("items", []):
            status = item.get("status")
            if status == ItemState.DELETED.value:
                continue
            if status == ItemState.SUBMITTED.value:
                has_submitted = True
            else:
                all_submitted = False
        if not (all_submitted and has_submitted):
            return False
        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                "status": BatchState.ACTIVE.value,
                **_revision_guard(batch),
            },
            {
                "$set": {"status": BatchState.COMPLETED.value, "updatedAt": now},
                "$inc": {"revision": 1},
            },
        )
        if result.matched_count == 1:
            return True
    raise RuntimeError("complete_variant_batch_if_all_submitted lost too many races")


# ---------------------------------------------------------------------------
# Variant workflow writers (issue #613). All interactive writes classify a
# rejected predicate against a fresh read; all background writes return bool
# and are fenced by claim token + content revision + expiry + deletion.
# ---------------------------------------------------------------------------


async def request_variation_generation(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    original: dict[str, Any],
    expected_revision: int,
    now: datetime,
) -> None:
    """Confirm the submitted draft, snapshot it, and queue variant generation.

    One atomic write: saves/confirm the reviewed source, snapshots its
    semantic fields, clears any prior candidate/approval, bumps
    ``contentRevision`` and ``generationCount``, and enters ``queued``.
    Raises the domain conflict errors for stale revision / in-flight work.
    """
    await _load_batch_for_update(database, batch_id, user_id)
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            **_VARIANT_MODE_PREDICATE,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "contentRevision": expected_revision,
                    "variation.status": {
                        "$nin": [status.value for status in VARIATION_IN_FLIGHT]
                    },
                    # A live submit reservation wins the Generate-vs-submit
                    # race: never confirm a variant into an in-flight submit.
                    "$or": [
                        {"variation.submitReservation": {"$in": [None]}},
                        {"variation.submitReservation.expiresAt": {"$lte": now}},
                    ],
                    **_ITEM_ACTIONABLE_PREDICATE,
                }
            },
        },
        {
            "$set": {
                "items.$.draft.text": original["text"],
                "items.$.draft.problemType": original["problemType"],
                "items.$.draft.graphDsl": original["graphDsl"],
                "items.$.draft.correctAnswer": original["correctAnswer"],
                "items.$.draft.subject": original["subject"],
                "items.$.variation.original": original,
                "items.$.variation.candidate": None,
                "items.$.variation.validation": None,
                "items.$.variation.validatedRevision": None,
                "items.$.variation.attestation": None,
                "items.$.variation.status": VariationStatus.QUEUED.value,
                "items.$.variation.queuedAt": now,
                "items.$.variation.claimToken": None,
                "items.$.variation.leaseUntil": None,
                # Generate won over an expired reservation: clear it so the
                # stale submit completion can never record a submission.
                "items.$.variation.submitReservation": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {
                "items.$.contentRevision": 1,
                "items.$.variation.generationCount": 1,
                "revision": 1,
            },
        },
    )
    if result.matched_count == 0:
        batch = await _load_batch_for_update(database, batch_id, user_id)
        _classify_variation_conflict(_find_item(batch, item_id), expected_revision)


async def update_item_draft_variant(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    draft_update: dict[str, Any],
    expected_revision: int,
    now: datetime,
) -> None:
    """Variant-mode draft edit with semantic invalidation.

    A semantic source change atomically invalidates the variation (cancels
    in-flight work, clears candidate and current approval) and bumps
    ``contentRevision``; a no-op/full-form save or tag-only edit does not.
    """
    collection = _collection(database)
    allowed = ("text", "problemType", "graphDsl", "correctAnswer", "tags", "subject")
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        item = _find_item(batch, item_id)
        if item is None:
            raise VariationNotFoundError("Item not found")
        if item.get("contentRevision") != expected_revision:
            raise RevisionMismatchError(
                f"expectedRevision {expected_revision} does not match item "
                f"contentRevision {item.get('contentRevision')}"
            )

        draft = dict(item.get("draft") or {})
        merged_draft = {**draft}
        for key in allowed:
            if key in draft_update:
                merged_draft[key] = draft_update[key]

        semantic_changed = has_semantic_change(draft, merged_draft)

        set_fields: dict[str, Any] = {
            "items.$.updatedAt": now,
            "updatedAt": now,
        }
        for key in allowed:
            if key in draft_update:
                set_fields[f"items.$.draft.{key}"] = draft_update[key]
        update: dict[str, Any] = {"$set": set_fields, "$inc": {"revision": 1}}
        if semantic_changed:
            update["$set"].update(
                {
                    # Cancel any attempt and discard the confirmed snapshot,
                    # candidate and approval; the old claim can never land
                    # after this revision bump.
                    "items.$.variation.status": VariationStatus.NOT_REQUESTED.value,
                    "items.$.variation.original": None,
                    "items.$.variation.candidate": None,
                    "items.$.variation.validation": None,
                    "items.$.variation.validatedRevision": None,
                    "items.$.variation.attestation": None,
                    "items.$.variation.claimToken": None,
                    "items.$.variation.leaseUntil": None,
                }
            )
            update["$inc"]["items.$.contentRevision"] = 1

        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                **_revision_guard(batch),
                "items": {
                    "$elemMatch": {
                        "itemId": item_id,
                        "contentRevision": expected_revision,
                        **_ITEM_ACTIONABLE_PREDICATE,
                    }
                },
            },
            update,
        )
        if result.matched_count == 1:
            return
    raise RuntimeError("update_item_draft_variant lost too many concurrent races")


async def edit_variation_candidate(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    candidate_update: dict[str, Any],
    tags: list[str] | None,
    expected_revision: int,
    now: datetime,
) -> None:
    """Edit a ready/needs-validation/failed candidate.

    A semantic candidate change enters ``needs-validation`` and clears the
    current approval; tags alone never invalidate (they live in the shared
    ``item.draft.tags``). A mismatched candidate type is preserved on purpose
    so validation can FAIL with evidence. A ``failed`` item may be edited
    (#665): fixing the standard answer after an answer-kind FAIL re-enters
    needs-validation with the stale FAIL report retained.
    """
    collection = _collection(database)
    allowed = ("text", "problemType", "graphDsl", "correctAnswer")
    for _ in range(_MAX_OCC_ATTEMPTS):
        batch = await _load_batch_for_update(database, batch_id, user_id)
        item = _find_item(batch, item_id)
        if item is None:
            raise VariationNotFoundError("Item not found")

        variation = dict(item.get("variation") or {})
        merged_candidate = {**(variation.get("candidate") or {}), **candidate_update}
        semantic_changed = has_semantic_change(
            variation.get("candidate"), merged_candidate
        )

        set_fields: dict[str, Any] = {
            "items.$.variation.candidate": merged_candidate,
            "items.$.updatedAt": now,
            "updatedAt": now,
        }
        update: dict[str, Any] = {"$set": set_fields, "$inc": {"revision": 1}}
        if semantic_changed:
            update["$set"].update(
                {
                    "items.$.variation.status": VariationStatus.NEEDS_VALIDATION.value,
                    # #648: the stored report stays visible (labeled stale);
                    # only the approval pointer and attestation are cleared.
                    "items.$.variation.validatedRevision": None,
                    "items.$.variation.attestation": None,
                }
            )
            update["$inc"]["items.$.contentRevision"] = 1
        if tags is not None:
            update["$set"]["items.$.draft.tags"] = tags

        result = await collection.update_one(
            {
                "_id": _object_id(batch_id),
                "userId": user_id,
                **_revision_guard(batch),
                "items": {
                    "$elemMatch": {
                        "itemId": item_id,
                        "contentRevision": expected_revision,
                        "variation.status": {
                            "$in": [
                                VariationStatus.READY.value,
                                VariationStatus.NEEDS_VALIDATION.value,
                                VariationStatus.FAILED.value,
                            ]
                        },
                        **_ITEM_ACTIONABLE_PREDICATE,
                    }
                },
            },
            update,
        )
        if result.matched_count == 1:
            return
        fresh = _find_item(await _load_batch_for_update(database, batch_id, user_id), item_id)
        _classify_variation_conflict(fresh, expected_revision)
    raise RuntimeError("edit_variation_candidate lost too many concurrent races")


async def request_variation_revalidation(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    expected_revision: int,
    now: datetime,
) -> None:
    """Queue validator-only work for a needs-validation candidate.

    Keeps source and candidate, clears the current approval, and does not
    touch ``generationCount`` or ``contentRevision`` (claim-token fencing
    separates consecutive validator-only runs).
    """
    await _load_batch_for_update(database, batch_id, user_id)
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            **_VARIANT_MODE_PREDICATE,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "contentRevision": expected_revision,
                    "variation.status": VariationStatus.NEEDS_VALIDATION.value,
                    **_ITEM_ACTIONABLE_PREDICATE,
                }
            },
        },
        {
            "$set": {
                "items.$.variation.status": VariationStatus.QUEUED.value,
                "items.$.variation.validation": None,
                "items.$.variation.validatedRevision": None,
                # Defensive: legacy documents may carry an attestation into
                # needs-validation; a queued validator run supersedes it.
                "items.$.variation.attestation": None,
                "items.$.variation.queuedAt": now,
                "items.$.variation.claimToken": None,
                "items.$.variation.leaseUntil": None,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    if result.matched_count == 0:
        batch = await _load_batch_for_update(database, batch_id, user_id)
        _classify_variation_conflict(_find_item(batch, item_id), expected_revision)


async def attest_variation_validation(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    expected_revision: int,
    now: datetime,
) -> None:
    """Restore READY by explicit user attestation (#648, #658).

    One atomic write with the preconditions inside the update predicate —
    two eligibility branches under a top-level ``$or``, both pinned on the
    item id, current revision and an actionable item: (a) needs-validation
    with a stored PASS report (#648 stale-PASS); (b) needs-validation or
    failed with a FAIL whose failures are all check- or answer-kind —
    validator judgment or answer comparison the teacher may override; any
    non-check/answer (or kind-less legacy) failure entry fails the branch
    (#658, #665). ``validatedRevision`` stays None
    so the two admission branches (validator-covered vs user-attested)
    remain mutually exclusive. The stored report is never mutated; the one
    exception is the startup kind-only legacy backfill, which retags
    failure kinds without touching evidence or report content.
    """
    await _load_batch_for_update(database, batch_id, user_id)
    attest_item = {
        "itemId": item_id,
        "contentRevision": expected_revision,
        **_ITEM_ACTIONABLE_PREDICATE,
    }
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            **_VARIANT_MODE_PREDICATE,
            # One element predicate whose ``$or`` covers both eligibility
            # branches. The positional ``items.$`` update requires a single
            # top-level array condition: real MongoDB rejects a positional
            # update when the ``$or`` sits at document level (surfaced by
            # the #658 production-shaped manual verification on mongo 4.4).
            "items": {
                "$elemMatch": {
                    **attest_item,
                    "$or": [
                        {
                            "variation.status": (
                                VariationStatus.NEEDS_VALIDATION.value
                            ),
                            "variation.validation.verdict": "pass",
                        },
                        {
                            "variation.status": {
                                "$in": [
                                    VariationStatus.NEEDS_VALIDATION.value,
                                    VariationStatus.FAILED.value,
                                ]
                            },
                            "variation.validation.verdict": "fail",
                            "variation.validation.failures.0": {"$exists": True},
                            "variation.validation.failures": {
                                "$not": {
                                    "$elemMatch": {
                                        "kind": {"$nin": ["check", "answer"]}
                                    }
                                }
                            },
                        },
                    ],
                }
            },
        },
        {
            "$set": {
                "items.$.variation.status": VariationStatus.READY.value,
                "items.$.variation.attestation": {
                    "revision": expected_revision,
                    "at": now,
                },
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    if result.matched_count == 0:
        batch = await _load_batch_for_update(database, batch_id, user_id)
        _classify_variation_conflict(_find_item(batch, item_id), expected_revision)


async def claim_variation_work(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    lease_timeout_seconds: int,
    now: datetime,
) -> dict[str, Any] | None:
    """Atomically claim one item's variation work.

    Targets ``generating`` when no candidate is persisted (new generation or
    crash before checkpoint) and ``validating`` when the candidate checkpoint
    exists (revalidate, or crash recovery resuming validation). Claims check
    expiry, deletion and the item's current content revision; returns the
    claimed item (with the new claim token) or None.
    """
    collection = _collection(database)
    batch = await _load_batch_for_update(database, batch_id, user_id)
    item = _find_item(batch, item_id)
    if item is None:
        return None
    variation = item.get("variation") or {}
    if variation.get("status") == VariationStatus.NOT_REQUESTED.value:
        return None
    if variation.get("status") in [
        VariationStatus.READY.value,
        VariationStatus.FAILED.value,
        VariationStatus.NEEDS_VALIDATION.value,
    ]:
        return None
    has_candidate = variation.get("candidate") is not None
    target = (
        VariationStatus.VALIDATING.value if has_candidate
        else VariationStatus.GENERATING.value
    )
    token = str(uuid4())
    lease_until = now + timedelta(seconds=lease_timeout_seconds)
    claimed = await collection.find_one_and_update(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now},
            **_VARIANT_MODE_PREDICATE,
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "contentRevision": item.get("contentRevision"),
                    **_ITEM_ACTIONABLE_PREDICATE,
                    "variation.status": {
                        "$in": [
                            VariationStatus.QUEUED.value,
                            VariationStatus.GENERATING.value,
                            VariationStatus.VALIDATING.value,
                        ]
                    },
                    "$or": [
                        {"variation.status": VariationStatus.QUEUED.value},
                        {"variation.leaseUntil": {"$lte": now}},
                    ],
                    "variation.candidate": (
                        {"$ne": None} if has_candidate else {"$in": [None]}
                    ),
                }
            },
        },
        {
            "$set": {
                "items.$.variation.status": target,
                "items.$.variation.claimToken": token,
                "items.$.variation.leaseUntil": lease_until,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if claimed is None:
        return None
    for updated_item in claimed.get("items", []):
        if updated_item.get("itemId") == item_id:
            updated_item["variation"]["claimToken"] = token
            return updated_item
    return None


async def renew_variation_lease(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    token: str,
    lease_timeout_seconds: int,
    now: datetime,
) -> bool:
    """Extend the lease of an in-flight claim the caller still owns.

    Ownership requires a live lease: once the deadline passes the claim is
    stale even if no other worker has reclaimed it yet, so renewal is
    refused and the caller must discard its in-flight work.
    """
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now},
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "variation.claimToken": token,
                    "variation.leaseUntil": {"$gt": now},
                    "variation.status": {
                        "$in": [
                            VariationStatus.GENERATING.value,
                            VariationStatus.VALIDATING.value,
                        ]
                    },
                    **_ITEM_ACTIONABLE_PREDICATE,
                }
            },
        },
        {
            "$set": {
                "items.$.variation.leaseUntil": now
                + timedelta(seconds=lease_timeout_seconds),
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    return result.matched_count == 1


async def save_variation_candidate_checkpoint(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    token: str,
    claimed_revision: int,
    candidate: dict[str, Any],
    now: datetime,
) -> bool:
    """Persist the generated candidate and move the claim to ``validating``.

    Snapshotting before any validator call means a crash or reclaim resumes
    validation from the persisted candidate instead of regenerating.
    """
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now},
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "variation.claimToken": token,
                    "variation.leaseUntil": {"$gt": now},
                    "variation.status": VariationStatus.GENERATING.value,
                    "contentRevision": claimed_revision,
                    **_ITEM_ACTIONABLE_PREDICATE,
                }
            },
        },
        {
            "$set": {
                "items.$.variation.candidate": candidate,
                "items.$.variation.status": VariationStatus.VALIDATING.value,
                "items.$.updatedAt": now,
                "updatedAt": now,
            },
            "$inc": {"revision": 1},
        },
    )
    return result.matched_count == 1


async def save_variation_result(
    database: Any,
    batch_id: str | ObjectId,
    user_id: Any,
    item_id: str,
    *,
    token: str,
    claimed_revision: int,
    verdict: str,
    validation: dict[str, Any],
    candidate_present: bool,
    now: datetime,
) -> bool:
    """Land a validation verdict only for the current claim.

    A stale token, a superseded revision (semantic edit invalidated the
    attempt), an expired batch, an expired lease, or a deleted/submitted
    item all reject the write, so no old result can become ready.

    Status mapping (#671): pass lands ``ready``; a fail lands
    ``needs-validation`` when a candidate is stored and every failure is a
    model-execution kind (no verdict was produced, so Revalidate applies);
    every other fail lands ``failed``. This is the single
    verdict-to-status implementation.
    """
    if verdict not in ("pass", "fail"):
        raise ValueError(f"Invalid variation verdict: {verdict}")
    if verdict == "pass":
        status = VariationStatus.READY.value
    elif candidate_present and is_execution_only_failure(validation):
        status = VariationStatus.NEEDS_VALIDATION.value
    else:
        status = VariationStatus.FAILED.value
    set_fields: dict[str, Any] = {
        "items.$.variation.status": status,
        "items.$.variation.validation": validation,
        "items.$.variation.claimToken": None,
        "items.$.variation.leaseUntil": None,
        "items.$.updatedAt": now,
        "updatedAt": now,
    }
    if verdict == "pass":
        set_fields["items.$.variation.validatedRevision"] = claimed_revision
    result = await _collection(database).update_one(
        {
            "_id": _object_id(batch_id),
            "userId": user_id,
            "status": BatchState.ACTIVE.value,
            "expiresAt": {"$gt": now},
            "items": {
                "$elemMatch": {
                    "itemId": item_id,
                    "variation.claimToken": token,
                    "variation.leaseUntil": {"$gt": now},
                    "variation.status": {
                        "$in": [
                            VariationStatus.GENERATING.value,
                            VariationStatus.VALIDATING.value,
                        ]
                    },
                    "contentRevision": claimed_revision,
                    **_ITEM_ACTIONABLE_PREDICATE,
                }
            },
        },
        {"$set": set_fields, "$inc": {"revision": 1}},
    )
    return result.matched_count == 1


async def find_cleanup_candidates(
    database: Any,
    *,
    now: datetime | None = None,
) -> list[Document]:
    current = now or _now()
    query = {
        "$or": [
            {"status": BatchState.EXPIRED.value},
            {"status": BatchState.COMPLETED.value},
            {
                "status": BatchState.ACTIVE.value,
                "expiresAt": {"$lte": current},
            },
        ]
    }
    cursor = _collection(database).find(query)
    return await cursor.to_list(length=None)


async def mark_batch_cleaned(
    database: Any,
    batch_id: str | ObjectId,
    *,
    now: datetime | None = None,
) -> None:
    current = now or _now()
    await _collection(database).update_one(
        {"_id": _object_id(batch_id)},
        {
            "$set": {"status": BatchState.DELETED.value, "updatedAt": current},
            "$inc": {"revision": 1},
        },
    )


async def ensure_batch_indexes(database: Any) -> None:
    collection = _collection(database)
    create_index = getattr(collection, "create_index", None)
    if not callable(create_index):
        return
    for index in BATCH_INDEXES:
        await create_index(index["keys"], name=index["name"])
