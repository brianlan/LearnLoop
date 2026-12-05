from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from bson import ObjectId
from botocore.exceptions import ClientError

from app.domain.ingestion import BatchState, ImageState, ItemState
from app.infrastructure.config.settings import Settings
from app.infrastructure.ingestion import (
    add_items_for_image,
    add_source_image,
    build_source_image,
    cleanup_batch_media,
    create_batch,
    find_cleanup_candidates,
    get_active_batch_for_user,
    get_batch,
    is_batch_expired,
    mark_batch_cleaned,
    run_batch_cleanup,
)
from app.infrastructure.ingestion.repository import (
    INGESTION_BATCHES_COLLECTION,
    INGESTION_BATCH_OWNERS_COLLECTION,
    BatchBusyError,
    BatchClosedError,
    abandon_batch,
    commit_image_boxes,
    complete_variant_batch_if_all_submitted,
    extend_batch_expiry,
    get_latest_expired_unfinished_batch_for_user,
    supersede_active_batches_for_user,
    delete_batch_image,
    mark_item_deleted,
    reserve_items_for_original_submit,
    reset_item_for_retry,
    recover_stale_image_detections,
    is_detection_lease_valid,
    save_image_boxes_and_subject,
    save_image_detection_failure,
    save_image_detection_success,
    save_item_extraction_failure,
    save_item_extraction_success,
    start_image_detection,
    submit_items_and_complete_batch,
    undo_item_deletion,
    update_item_draft,
)
from app.infrastructure.storage.s3 import StorageObjectNotFoundError
from app.problem_variation import backfill_variation_failure_kinds
from tests.conftest import FakeDatabase, FakeStorage


class StrictStorage(FakeStorage):
    """Raises when deleting a missing object so cleanup exception handling is exercised."""

    def delete_object(self, bucket: str, key: str) -> None:
        if (bucket, key) not in self._objects:
            raise StorageObjectNotFoundError(key)
        super().delete_object(bucket, key)


class AccessDeniedStorage(FakeStorage):
    """Simulates a non-missing object-store failure so cleanup does not swallow real errors."""

    def delete_object(self, bucket: str, key: str) -> None:
        raise ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "Access denied"}},
            "DeleteObject",
        )


@pytest.fixture
def database() -> FakeDatabase:
    return FakeDatabase()


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def settings() -> Settings:
    return Settings(bulk_ingestion_batch_ttl_seconds=3600)


@pytest.fixture
def user_id() -> ObjectId:
    return ObjectId()


@pytest.mark.asyncio
async def test_create_batch_persists_and_loads(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["userId"] == user_id
    assert loaded["status"] == BatchState.ACTIVE.value
    assert loaded["images"] == []
    assert loaded["items"] == []
    assert loaded["expiresAt"] > loaded["createdAt"]


@pytest.mark.asyncio
async def test_get_active_batch_for_user_returns_unexpired_active(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    now = datetime.now(UTC)
    await create_batch(database, user_id, settings, now=now)

    active = await get_active_batch_for_user(database, user_id, now=now)
    assert active is not None
    assert active["status"] == BatchState.ACTIVE.value


@pytest.mark.asyncio
async def test_get_active_batch_for_user_ignores_expired(
    database: FakeDatabase,
    user_id: ObjectId,
) -> None:
    now = datetime.now(UTC)
    short_settings = Settings(bulk_ingestion_batch_ttl_seconds=1)
    await create_batch(database, user_id, short_settings, now=now)

    active = await get_active_batch_for_user(database, user_id, now=now + timedelta(seconds=2))
    assert active is None


@pytest.mark.asyncio
async def test_get_active_batch_for_user_returns_newest_when_multiple_active(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    # Legacy duplicates (#726): force the older batch back to active so the
    # sort (updatedAt desc, createdAt desc) decides which one is returned.
    first = await create_batch(database, user_id, settings, now=NOW)
    second = await create_batch(database, user_id, settings, now=NOW + timedelta(seconds=5))
    await database["ingestion_batches"].update_one(
        {"_id": first["_id"]},
        {"$set": {"status": BatchState.ACTIVE.value}},
    )

    active = await get_active_batch_for_user(database, user_id, now=NOW + timedelta(seconds=10))

    assert active is not None
    assert active["_id"] == second["_id"]


@pytest.mark.asyncio
async def test_create_batch_supersedes_prior_active_batches(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    superseded_at = NOW + timedelta(seconds=5)
    first = await create_batch(database, user_id, settings, now=NOW)
    second = await create_batch(database, user_id, settings, now=superseded_at)

    loaded = await get_batch(database, first["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.EXPIRED.value
    assert loaded["closedReason"] == "superseded"
    assert loaded["updatedAt"] == superseded_at

    # EXPIRED (not DELETED) so find_cleanup_candidates still cleans S3 media.
    candidates = await find_cleanup_candidates(database, now=superseded_at)
    candidate_ids = {candidate["_id"] for candidate in candidates}
    assert first["_id"] in candidate_ids
    assert second["_id"] not in candidate_ids


@pytest.mark.asyncio
async def test_add_source_image_round_trips(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/img.png",
        content_type="image/png",
        size_bytes=42,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )

    image = await add_source_image(
        database,
        batch["_id"],
        user_id,
        source_image,
        order=0,
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert len(loaded["images"]) == 1
    stored_image = loaded["images"][0]
    assert stored_image["imageId"] == image["imageId"]
    assert stored_image["status"] == ImageState.UPLOADED.value
    assert stored_image["sourceImage"] == source_image
    assert stored_image["detection"]["failureCode"] is None


@pytest.mark.asyncio
async def test_add_items_for_image_commits_image_and_creates_items(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/img.png",
        content_type="image/png",
        size_bytes=42,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    image = await add_source_image(database, batch["_id"], user_id, source_image, order=0)

    items = await add_items_for_image(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        item_count=2,
        starting_order=0,
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert len(loaded["images"]) == 1
    assert loaded["images"][0]["status"] == ImageState.COMMITTED.value
    assert loaded["images"][0]["committedAt"] is not None
    assert len(loaded["items"]) == 2
    for index, item in enumerate(loaded["items"]):
        assert item["itemId"] == items[index]["itemId"]
        assert item["imageId"] == image["imageId"]
        assert item["status"] == ItemState.QUEUED.value
        assert item["draft"] == {
            "text": None,
            "problemType": None,
            "graphDsl": None,
            "correctAnswer": None,
            "tags": [],
            "subject": None,
        }
        assert item["extraction"]["failureCode"] is None
        assert item["retryCount"] == 0
        assert item["submit"]["submittedProblemId"] is None
        assert item["origin"]["batchId"] == str(batch["_id"])
        assert item["origin"]["itemId"] == item["itemId"]


@pytest.mark.asyncio
async def test_find_cleanup_candidates_includes_expired_and_completed(
    database: FakeDatabase,
    user_id: ObjectId,
) -> None:
    now = datetime.now(UTC)
    short_settings = Settings(bulk_ingestion_batch_ttl_seconds=1)

    expired_active = await create_batch(database, user_id, short_settings, now=now)
    completed = await create_batch(database, user_id, Settings(bulk_ingestion_batch_ttl_seconds=3600), now=now)
    await database["ingestion_batches"].update_one(
        {"_id": completed["_id"]},
        {"$set": {"status": BatchState.COMPLETED.value}},
    )
    expired_terminal = await create_batch(database, user_id, short_settings, now=now)
    await database["ingestion_batches"].update_one(
        {"_id": expired_terminal["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )
    fresh = await create_batch(database, user_id, Settings(bulk_ingestion_batch_ttl_seconds=3600), now=now)

    candidates = await find_cleanup_candidates(database, now=now + timedelta(seconds=2))
    candidate_ids = {candidate["_id"] for candidate in candidates}

    assert expired_active["_id"] in candidate_ids
    assert completed["_id"] in candidate_ids
    assert expired_terminal["_id"] in candidate_ids
    assert fresh["_id"] not in candidate_ids


@pytest.mark.asyncio
async def test_cleanup_deletes_source_and_crop_media(
    database: FakeDatabase,
    storage: FakeStorage,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/source.png",
        content_type="image/png",
        size_bytes=10,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    image = await add_source_image(database, batch["_id"], user_id, source_image, order=0)
    items = await add_items_for_image(
        database, batch["_id"], user_id, image["imageId"], item_count=1, starting_order=0
    )

    crop_key = "users/u/crop.png"
    items[0]["crop"] = {"bucket": "media", "objectKey": crop_key}
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": items}},
    )
    storage.seed("media", source_image["objectKey"], b"source")
    storage.seed("media", crop_key, b"crop")
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )

    cleaned = await run_batch_cleanup(database, storage)

    assert cleaned == 1
    with pytest.raises(StorageObjectNotFoundError):
        storage.get_object("media", source_image["objectKey"])
    with pytest.raises(StorageObjectNotFoundError):
        storage.get_object("media", crop_key)
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.DELETED.value


@pytest.mark.asyncio
async def test_cleanup_preserves_crop_referenced_by_saved_problem(
    database: FakeDatabase,
    storage: FakeStorage,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    """A crop stored as a saved Problem's sourceImage survives cleanup (#726)."""
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/source.png",
        content_type="image/png",
        size_bytes=10,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    image = await add_source_image(database, batch["_id"], user_id, source_image, order=0)
    items = await add_items_for_image(
        database, batch["_id"], user_id, image["imageId"], item_count=2, starting_order=0
    )

    owned_crop_key = "users/u/crop-owned.png"
    spare_crop_key = "users/u/crop-spare.png"
    items[0]["crop"] = {"bucket": "media", "objectKey": owned_crop_key}
    items[1]["crop"] = {"bucket": "media", "objectKey": spare_crop_key}
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": items}},
    )
    storage.seed("media", source_image["objectKey"], b"source")
    storage.seed("media", owned_crop_key, b"owned")
    storage.seed("media", spare_crop_key, b"spare")

    # An original submit stored the crop as the Problem's source image; a
    # soft-deleted problem can be restored, so it protects the crop too.
    await database["problems"].insert_one(
        {
            "userId": user_id,
            "sourceImage": {"bucket": "media", "objectKey": owned_crop_key},
            "isDeleted": True,
        }
    )

    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )
    cleaned = await run_batch_cleanup(database, storage)
    assert cleaned == 1

    # The problem-owned crop survives; temporary media is removed.
    assert storage.get_object("media", owned_crop_key) == b"owned"
    with pytest.raises(StorageObjectNotFoundError):
        storage.get_object("media", spare_crop_key)
    with pytest.raises(StorageObjectNotFoundError):
        storage.get_object("media", source_image["objectKey"])


@pytest.mark.asyncio
async def test_cleanup_ignores_missing_media(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    storage = StrictStorage()
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/missing.png",
        content_type="image/png",
        size_bytes=10,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    await add_source_image(database, batch["_id"], user_id, source_image, order=0)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )

    cleaned = await run_batch_cleanup(database, storage)

    assert cleaned == 1
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.DELETED.value


@pytest.mark.asyncio
async def test_cleanup_re_raises_non_missing_object_store_errors(
    database: FakeDatabase,
    storage: FakeStorage,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    storage = AccessDeniedStorage()
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/denied.png",
        content_type="image/png",
        size_bytes=10,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    await add_source_image(database, batch["_id"], user_id, source_image, order=0)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )

    with pytest.raises(ClientError):
        await run_batch_cleanup(database, storage)

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.EXPIRED.value


@pytest.mark.asyncio
async def test_cleanup_does_not_touch_unrelated_media(
    database: FakeDatabase,
    storage: FakeStorage,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)
    source_image = build_source_image(
        bucket="media",
        object_key="users/u/source.png",
        content_type="image/png",
        size_bytes=10,
        sha256="sha",
        uploaded_at=datetime.now(UTC),
    )
    await add_source_image(database, batch["_id"], user_id, source_image, order=0)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )
    storage.seed("media", "users/u/other.png", b"other")
    storage.seed("media", source_image["objectKey"], b"source")

    await run_batch_cleanup(database, storage)

    assert storage.get_object("media", "users/u/other.png") == b"other"


@pytest.mark.asyncio
async def test_is_batch_expired(
    database: FakeDatabase,
    user_id: ObjectId,
) -> None:
    now = datetime.now(UTC)
    batch = await create_batch(database, user_id, Settings(bulk_ingestion_batch_ttl_seconds=1), now=now)

    assert is_batch_expired(batch, now=now + timedelta(seconds=2)) is True
    assert is_batch_expired(batch, now=now) is False


@pytest.mark.asyncio
async def test_mark_batch_cleaned(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
) -> None:
    batch = await create_batch(database, user_id, settings)
    await mark_batch_cleaned(database, batch["_id"])

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.DELETED.value


# ---------------------------------------------------------------------------
# Characterization tests for ingestion repository mutation behavior.
#
# These tests lock the exact write payloads (update_one $set field sets and
# resulting stored document state) for the bulk-ingestion repository mutation
# functions so that a future helper-extraction refactor can be verified to
# preserve behavior. claim_item (find_one_and_update / atomic path) is
# intentionally out of scope.
# ---------------------------------------------------------------------------

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def _source_image() -> dict[str, Any]:
    return build_source_image(
        bucket="media",
        object_key="users/u/img.png",
        content_type="image/png",
        size_bytes=42,
        sha256="sha",
        uploaded_at=NOW,
    )


async def _batch_with_image(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> tuple[dict[str, Any], dict[str, Any]]:
    batch = await create_batch(database, user_id, settings, now=NOW)
    image = await add_source_image(database, batch["_id"], user_id, _source_image(), order=0, now=NOW)
    return batch, image


async def _batch_with_items(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    batch, image = await _batch_with_image(database, user_id, settings)
    items = await add_items_for_image(
        database, batch["_id"], user_id, image["imageId"], item_count=1, starting_order=0, now=NOW
    )
    return batch, image, items


@pytest.mark.asyncio
async def test_start_image_detection_sets_image_to_detecting(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)

    await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW,
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["updatedAt"] == NOW
    stored = loaded["images"][0]
    assert stored["status"] == ImageState.DETECTING.value
    assert stored["updatedAt"] == NOW
    # The claim is tracked with a token and lease; untouched fields survive.
    assert stored["detection"]["detectToken"]
    assert stored["detection"]["detectLeaseUntil"] == NOW + timedelta(seconds=60)
    assert stored["detection"].get("failureCode") is None
    assert stored["boxes"] == []


@pytest.mark.asyncio
async def test_save_image_detection_success_sets_ready_with_detection_payload(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    # The legal flow: detection must be in flight before a result can land.
    detect_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert detect_token is not None
    boxes = [{"x": 1, "y": 2, "w": 3, "h": 4}]
    raw = {"provider": "resp"}

    await save_image_detection_success(
        database, batch["_id"], user_id, image["imageId"],
        subject="math", boxes=boxes, model="vlm-1", raw_provider_response=raw,
        detect_token=detect_token, now=NOW,
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    stored = loaded["images"][0]
    assert stored["status"] == ImageState.READY.value
    assert stored["subject"] == "math"
    assert stored["boxes"] == boxes
    assert stored["detection"] == {
        "model": "vlm-1",
        "rawProviderResponse": raw,
        "failureCode": None,
        "failureMessage": None,
    }
    assert stored["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW


@pytest.mark.asyncio
async def test_save_image_detection_failure_sets_detect_failed_with_detection_payload(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    # The legal flow: detection must be in flight before a failure can land.
    detect_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert detect_token is not None

    await save_image_detection_failure(
        database, batch["_id"], user_id, image["imageId"],
        failure_code="VLM_FAILED", failure_message="boom",
        detect_token=detect_token, now=NOW,
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    stored = loaded["images"][0]
    assert stored["status"] == ImageState.DETECT_FAILED.value
    assert stored["detection"] == {
        "model": None,
        "rawProviderResponse": None,
        "failureCode": "VLM_FAILED",
        "failureMessage": "boom",
    }
    assert stored["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW


@pytest.mark.asyncio
async def test_start_image_detection_reclaims_only_lease_expired_detecting(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)

    live_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert live_token is not None

    # A live lease keeps its owner; a retry cannot steal the claim.
    assert (
        await start_image_detection(
            database,
            batch["_id"],
            user_id,
            image["imageId"],
            lease_until=NOW + timedelta(seconds=90),
            now=NOW + timedelta(seconds=1),
        )
        is None
    )

    # Once the lease expires, the interrupted claim is re-claimable.
    retry_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=120),
        now=NOW + timedelta(seconds=61),
    )
    assert retry_token is not None and retry_token != live_token
    stored = (await get_batch(database, batch["_id"], user_id))["images"][0]
    assert stored["detection"]["detectToken"] == retry_token

    # Terminal images can never be claimed again.
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"images.0.status": ImageState.COMMITTED.value}},
    )
    assert (
        await start_image_detection(
            database,
            batch["_id"],
            user_id,
            image["imageId"],
            lease_until=NOW + timedelta(seconds=120),
            now=NOW + timedelta(seconds=62),
        )
        is None
    )


@pytest.mark.asyncio
async def test_detection_results_reject_stale_detect_token(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    stale_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=1),
        now=NOW,
    )
    assert stale_token is not None

    # A retry re-claims the expired lease with a fresh token.
    fresh_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW + timedelta(seconds=2),
    )
    assert fresh_token is not None and fresh_token != stale_token

    # The stale attempt's writes must not land on the newer claim.
    await save_image_detection_success(
        database, batch["_id"], user_id, image["imageId"],
        subject="math", boxes=[{"x": 1, "y": 1, "w": 2, "h": 2}],
        model="vlm", raw_provider_response={},
        detect_token=stale_token, now=NOW + timedelta(seconds=3),
    )
    await save_image_detection_failure(
        database, batch["_id"], user_id, image["imageId"],
        failure_code="LATE", failure_message="stale attempt",
        detect_token=stale_token, now=NOW + timedelta(seconds=3),
    )
    stored = (await get_batch(database, batch["_id"], user_id))["images"][0]
    assert stored["status"] == ImageState.DETECTING.value
    assert stored["boxes"] == []
    assert stored["detection"]["detectToken"] == fresh_token

    # The fresh claim's write still lands.
    await save_image_detection_success(
        database, batch["_id"], user_id, image["imageId"],
        subject="math", boxes=[{"x": 1, "y": 1, "w": 2, "h": 2}],
        model="vlm", raw_provider_response={},
        detect_token=fresh_token, now=NOW + timedelta(seconds=4),
    )
    stored = (await get_batch(database, batch["_id"], user_id))["images"][0]
    assert stored["status"] == ImageState.READY.value


@pytest.mark.asyncio
async def test_recovery_marks_lease_expired_and_legacy_detecting_failed(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    second_image = await add_source_image(
        database, batch["_id"], user_id, _source_image(), order=1, now=NOW
    )

    # Image 0: an expired lease; image 1: a legacy row without any lease.
    expired_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert expired_token is not None
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {
            "$set": {
                "images.1.status": ImageState.DETECTING.value,
                "images.1.updatedAt": NOW,
                "updatedAt": NOW,
            },
            "$inc": {"revision": 1},
        },
    )

    recovered = await recover_stale_image_detections(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=61)
    )
    assert recovered == 2
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded["images"][0]["status"] == ImageState.DETECT_FAILED.value
    assert loaded["images"][0]["detection"]["failureCode"] == "detection-lease-expired"
    assert loaded["images"][1]["status"] == ImageState.DETECT_FAILED.value


@pytest.mark.asyncio
async def test_recovery_keeps_live_lease_detecting(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    live_token = await start_image_detection(
        database,
        batch["_id"],
        user_id,
        image["imageId"],
        lease_until=NOW + timedelta(seconds=3600),
        now=NOW,
    )
    assert live_token is not None

    recovered = await recover_stale_image_detections(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=61)
    )
    assert recovered == 0
    stored = (await get_batch(database, batch["_id"], user_id))["images"][0]
    assert stored["status"] == ImageState.DETECTING.value
    assert stored["detection"]["detectToken"] == live_token


@pytest.mark.asyncio
async def test_save_image_boxes_and_subject_sets_ready_boxes_and_conditional_subject(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    boxes = [{"x": 0, "y": 0, "w": 1, "h": 1}]

    # With a subject: subject is set.
    await save_image_boxes_and_subject(
        database, batch["_id"], user_id, image["imageId"], subject="english", boxes=boxes, now=NOW
    )
    loaded = await get_batch(database, batch["_id"], user_id)
    stored = loaded["images"][0]
    assert stored["status"] == ImageState.READY.value
    assert stored["subject"] == "english"
    assert stored["boxes"] == boxes
    assert stored["updatedAt"] == NOW

    # With subject=None: subject is preserved (not overwritten).
    later = NOW + timedelta(seconds=10)
    await save_image_boxes_and_subject(
        database, batch["_id"], user_id, image["imageId"], subject=None, boxes=[], now=later
    )
    loaded = await get_batch(database, batch["_id"], user_id)
    stored = loaded["images"][0]
    assert stored["subject"] == "english"
    assert stored["boxes"] == []
    assert stored["updatedAt"] == later


@pytest.mark.asyncio
async def test_delete_batch_image_marks_image_and_items_deleted(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]

    await delete_batch_image(database, batch["_id"], user_id, image["imageId"], now=NOW)

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded["images"][0]["status"] == ImageState.DELETED.value
    assert loaded["images"][0]["updatedAt"] == NOW
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.DELETED.value
    assert item["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW


@pytest.mark.asyncio
async def test_delete_batch_image_only_deletes_the_targeted_images_items(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    """Regression: dotted array filters (``item.imageId``) must select only
    the requested image's items, not every item in the batch."""
    batch, image_a, items_a = await _batch_with_items(database, user_id, settings)
    source_image_b = build_source_image(
        bucket="media",
        object_key="users/u/img-b.png",
        content_type="image/png",
        size_bytes=42,
        sha256="sha-b",
        uploaded_at=NOW,
    )
    image_b = await add_source_image(database, batch["_id"], user_id, source_image_b, order=1, now=NOW)
    items_b = await add_items_for_image(
        database, batch["_id"], user_id, image_b["imageId"], item_count=1, starting_order=1, now=NOW
    )

    await delete_batch_image(database, batch["_id"], user_id, image_a["imageId"], now=NOW)

    loaded = await get_batch(database, batch["_id"], user_id)
    item_a = next(i for i in loaded["items"] if i["itemId"] == items_a[0]["itemId"])
    item_b = next(i for i in loaded["items"] if i["itemId"] == items_b[0]["itemId"])
    assert item_a["status"] == ItemState.DELETED.value
    # Image B's item must be untouched by image A's deletion.
    assert item_b["status"] == ItemState.QUEUED.value
    image_status = {img["imageId"]: img["status"] for img in loaded["images"]}
    assert image_status[image_a["imageId"]] == ImageState.DELETED.value
    assert image_status[image_b["imageId"]] == ImageState.COMMITTED.value


@pytest.mark.asyncio
async def test_commit_image_boxes_creates_items_and_is_idempotent(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image = await _batch_with_image(database, user_id, settings)
    boxes = [{"x": 1, "y": 1, "w": 2, "h": 2}, {"x": 3, "y": 3, "w": 1, "h": 1}]
    # Put boxes onto the image without committing (ready state with boxes).
    await save_image_boxes_and_subject(
        database, batch["_id"], user_id, image["imageId"], subject="math", boxes=boxes, now=NOW
    )

    created = await commit_image_boxes(database, batch["_id"], user_id, image["imageId"], now=NOW)
    assert len(created) == 2

    loaded = await get_batch(database, batch["_id"], user_id)
    stored_image = loaded["images"][0]
    assert stored_image["status"] == ImageState.COMMITTED.value
    assert stored_image["committedAt"] == NOW
    assert stored_image["updatedAt"] == NOW
    assert len(loaded["items"]) == 2
    for index, item in enumerate(loaded["items"]):
        assert item["imageId"] == image["imageId"]
        assert item["box"] == boxes[index]
        assert item["order"] == index
        assert item["status"] == ItemState.QUEUED.value
    assert loaded["updatedAt"] == NOW

    # Idempotent: re-committing returns existing non-deleted items without adding new ones.
    again = await commit_image_boxes(database, batch["_id"], user_id, image["imageId"], now=NOW)
    assert {i["itemId"] for i in again} == {i["itemId"] for i in created}
    loaded = await get_batch(database, batch["_id"], user_id)
    assert len(loaded["items"]) == 2


@pytest.mark.asyncio
async def test_save_item_extraction_success_sets_ready_payload_and_clears_lease(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    coll = database[INGESTION_BATCHES_COLLECTION]
    lease_until = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": lease_until}},
    )
    crop = {"bucket": "media", "objectKey": "users/u/crop.png"}
    draft = {"text": "2+2=?", "problemType": "short-answer"}
    extraction = {"success": True, "model": "vlm-1"}

    saved = await save_item_extraction_success(
        database, batch["_id"], user_id, item_id,
        crop=crop, draft=draft, extraction=extraction, lease_until=lease_until, now=NOW,
    )

    assert saved is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.READY.value
    assert item["crop"] == crop
    assert item["draft"] == draft
    assert item["extraction"] == extraction
    assert item["leaseUntil"] is None
    assert item["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW

    # Stale lease (or non-extracting status): no write, result False.
    later = NOW + timedelta(seconds=1)
    before = await get_batch(database, batch["_id"], user_id)
    assert await save_item_extraction_success(
        database, batch["_id"], user_id, item_id,
        crop={}, draft={}, extraction={}, lease_until=lease_until, now=later,
    ) is False
    assert await get_batch(database, batch["_id"], user_id) == before


@pytest.mark.asyncio
async def test_save_item_extraction_failure_sets_failed_and_clears_lease(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    coll = database[INGESTION_BATCHES_COLLECTION]
    lease_until = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": lease_until}},
    )
    extraction = {"success": False, "failureCode": "EXTRACTION_FAILED", "failureMessage": "boom"}

    saved = await save_item_extraction_failure(
        database, batch["_id"], user_id, item_id,
        extraction=extraction, lease_until=lease_until, now=NOW,
    )

    assert saved is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.FAILED.value
    assert item["extraction"] == extraction
    assert item["leaseUntil"] is None
    assert item["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW


@pytest.mark.asyncio
async def test_save_item_extraction_failure_rejects_stale_lease(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    coll = database[INGESTION_BATCHES_COLLECTION]
    lease_until = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": lease_until}},
    )

    saved = await save_item_extraction_failure(
        database, batch["_id"], user_id, item_id,
        extraction={"success": False, "failureCode": "X"},
        lease_until=NOW + timedelta(minutes=1),
        now=NOW,
    )

    assert saved is False
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.EXTRACTING.value
    assert item["leaseUntil"] == lease_until


@pytest.mark.asyncio
async def test_reset_item_for_retry_resets_failed_and_lease_expired_and_skips_ineligible(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    coll = database[INGESTION_BATCHES_COLLECTION]

    # EXTRACTING with lease -> failed -> queued.
    lease_until = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": lease_until}},
    )
    assert await save_item_extraction_failure(
        database, batch["_id"], user_id, item_id,
        extraction={"success": False, "failureCode": "X"},
        lease_until=lease_until, now=NOW,
    ) is True
    assert await reset_item_for_retry(database, batch["_id"], user_id, item_id, now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.QUEUED.value
    assert item["leaseUntil"] is None

    # EXTRACTING with expired lease -> queued.
    past = NOW - timedelta(seconds=1)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": past}},
    )
    assert await reset_item_for_retry(database, batch["_id"], user_id, item_id, now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.QUEUED.value
    assert item["leaseUntil"] is None

    # EXTRACTING with live lease -> ineligible.
    live = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": live}},
    )
    before = await get_batch(database, batch["_id"], user_id)
    assert await reset_item_for_retry(database, batch["_id"], user_id, item_id, now=NOW) is False
    assert await get_batch(database, batch["_id"], user_id) == before

    # READY (ineligible) -> False, unchanged.
    assert await save_item_extraction_success(
        database, batch["_id"], user_id, item_id,
        crop={"bucket": "b", "objectKey": "k"}, draft={"text": "t"},
        extraction={"success": True}, lease_until=live, now=NOW,
    ) is True
    assert await reset_item_for_retry(database, batch["_id"], user_id, item_id, now=NOW) is False
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.READY.value


@pytest.mark.asyncio
async def test_update_item_draft_merges_allowed_keys_and_returns_none_for_missing(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]

    updated = await update_item_draft(
        database, batch["_id"], user_id, item_id,
        draft_update={
            "text": "What is 2+2?",
            "problemType": "short-answer",
            "graphDsl": "g",
            "correctAnswer": "4",
            "tags": ["tag-a"],
            "subject": "math",
            "disallowedKey": "ignored",
        },
        now=NOW,
    )
    assert updated is not None
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["draft"]["text"] == "What is 2+2?"
    assert item["draft"]["problemType"] == "short-answer"
    assert item["draft"]["graphDsl"] == "g"
    assert item["draft"]["correctAnswer"] == "4"
    assert item["draft"]["tags"] == ["tag-a"]
    assert item["draft"]["subject"] == "math"
    assert "disallowedKey" not in item["draft"]
    assert item["updatedAt"] == NOW
    assert loaded["updatedAt"] == NOW

    # Missing item -> None.
    assert await update_item_draft(
        database, batch["_id"], user_id, "does-not-exist", draft_update={"text": "x"}, now=NOW
    ) is None


@pytest.mark.asyncio
async def test_mark_item_deleted_saves_previous_status_and_is_idempotent(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]

    assert await mark_item_deleted(database, batch["_id"], user_id, item_id, now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.DELETED.value
    assert item["previousStatus"] == ItemState.QUEUED.value
    assert item["deletedAt"] == NOW
    assert item["updatedAt"] == NOW

    # Idempotent: re-deleting a DELETED item returns True without changing state.
    later = NOW + timedelta(seconds=5)
    assert await mark_item_deleted(database, batch["_id"], user_id, item_id, now=later) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["deletedAt"] == NOW  # unchanged


async def _batch_with_two_items(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    batch, image = await _batch_with_image(database, user_id, settings)
    items = await add_items_for_image(
        database, batch["_id"], user_id, image["imageId"], item_count=2, starting_order=0, now=NOW
    )
    return batch, image, items


@pytest.mark.asyncio
async def test_mark_item_deleted_completes_batch_when_last_unsubmitted_deleted(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_two_items(database, user_id, settings)
    marked = [
        {**item, "status": ItemState.SUBMITTED.value} if i == 0 else item
        for i, item in enumerate(items)
    ]
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": marked}},
    )

    assert await mark_item_deleted(database, batch["_id"], user_id, items[1]["itemId"], now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.COMPLETED.value


@pytest.mark.asyncio
async def test_mark_item_deleted_keeps_batch_active_when_no_submitted_items(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    # 0 submitted items: staying active preserves undo_item_deletion (#726).
    batch, image, items = await _batch_with_two_items(database, user_id, settings)

    assert await mark_item_deleted(database, batch["_id"], user_id, items[0]["itemId"], now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.ACTIVE.value


@pytest.mark.asyncio
async def test_mark_item_deleted_keeps_batch_active_while_images_pending(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_two_items(database, user_id, settings)
    marked = [
        {**item, "status": ItemState.SUBMITTED.value} if i == 0 else item
        for i, item in enumerate(items)
    ]
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": marked}},
    )
    # A second, not-yet-committed image means work remains (#726).
    await add_source_image(database, batch["_id"], user_id, _source_image(), order=1, now=NOW)

    assert await mark_item_deleted(database, batch["_id"], user_id, items[1]["itemId"], now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.ACTIVE.value


@pytest.mark.asyncio
async def test_add_source_image_rejects_closed_batch(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch = await create_batch(database, user_id, settings, now=NOW)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )

    with pytest.raises(BatchClosedError):
        await add_source_image(
            database, batch["_id"], user_id, _source_image(), order=0, now=NOW
        )
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["images"] == []


@pytest.mark.asyncio
async def test_undo_item_deletion_rejects_completed_batch(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_two_items(database, user_id, settings)
    marked = [
        {**item, "status": ItemState.SUBMITTED.value} if i == 0 else item
        for i, item in enumerate(items)
    ]
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": marked}},
    )
    assert await mark_item_deleted(database, batch["_id"], user_id, items[1]["itemId"], now=NOW) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.COMPLETED.value

    # An undo racing past the route guard must not restore work into a
    # completed batch (#726): the write requires active status.
    assert await undo_item_deletion(
        database, batch["_id"], user_id, items[1]["itemId"], now=NOW
    ) is False
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.COMPLETED.value


def _with_live_reservation(
    items: list[dict[str, Any]], *, expires_at: Any
) -> list[dict[str, Any]]:
    return [
        {
            **item,
            "variation": {
                **(item.get("variation") or {}),
                "submitReservation": {"token": "tok-1", "expiresAt": expires_at},
            },
        }
        for item in items
    ]


@pytest.mark.asyncio
async def test_create_batch_writes_claim_to_owners_collection(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    await create_batch(database, user_id, settings, now=NOW)

    claim = await database["ingestion_batch_owners"].find_one({"_id": str(user_id)})
    assert claim is not None
    assert claim["activeBatchId"] is not None

    # The claim must never leak into the batch collection as a malformed
    # batch document (#726 review): every stored document is a real batch.
    stored = await database["ingestion_batches"].find({}).to_list(length=None)
    assert len(stored) == 1
    assert stored[0]["userId"] == user_id
    assert stored[0]["status"] == BatchState.ACTIVE.value
    assert stored[0]["expiresAt"] is not None


@pytest.mark.asyncio
async def test_abandon_batch_is_busy_while_submit_reservation_live(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, _image, items = await _batch_with_two_items(database, user_id, settings)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": _with_live_reservation(items, expires_at=NOW + timedelta(seconds=30))}},
    )

    with pytest.raises(BatchBusyError):
        await abandon_batch(database, batch["_id"], user_id, now=NOW)
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.ACTIVE.value

    # Once the reservation expires (crashed submit), closing succeeds.
    await abandon_batch(database, batch["_id"], user_id, now=NOW + timedelta(seconds=60))
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.EXPIRED.value
    assert loaded["closedReason"] == "abandoned"


@pytest.mark.asyncio
async def test_supersede_is_busy_while_submit_reservation_live(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, _image, items = await _batch_with_two_items(database, user_id, settings)
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": _with_live_reservation(items, expires_at=NOW + timedelta(seconds=30))}},
    )

    with pytest.raises(BatchBusyError):
        await supersede_active_batches_for_user(
            database, user_id, closed_reason="superseded", now=NOW
        )
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.ACTIVE.value


@pytest.mark.asyncio
async def test_variant_completion_respects_terminal_batch(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_two_items(database, user_id, settings)
    marked = [
        {**item, "status": ItemState.SUBMITTED.value}
        for item in items
    ]
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": marked, "status": BatchState.EXPIRED.value, "closedReason": "abandoned"}},
    )

    # A raced close after the last item committed must not spin the retry
    # loop or overwrite the terminal status (#726).
    assert (
        await complete_variant_batch_if_all_submitted(
            database, batch["_id"], user_id, now=NOW
        )
        is True
    )
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded is not None
    assert loaded["status"] == BatchState.EXPIRED.value


@pytest.mark.asyncio
async def test_original_submit_completion_respects_terminal_batch(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_two_items(database, user_id, settings)
    marked = [
        {**item, "status": ItemState.SUBMITTED.value}
        for item in items
    ]
    await database["ingestion_batches"].update_one(
        {"_id": batch["_id"]},
        {"$set": {"items": marked, "status": BatchState.EXPIRED.value, "closedReason": "abandoned"}},
    )

    result = await submit_items_and_complete_batch(
        database,
        batch["_id"],
        user_id,
        item_results=[],
        reservation_token="tok-gone",
        now=NOW,
    )
    assert result is not None
    assert result["status"] == BatchState.EXPIRED.value


@pytest.mark.asyncio
async def test_undo_item_deletion_restores_status_and_returns_false_when_not_deleted(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]

    # Not deleted -> False.
    assert await undo_item_deletion(database, batch["_id"], user_id, item_id, now=NOW) is False

    await mark_item_deleted(database, batch["_id"], user_id, item_id, now=NOW)
    later = NOW + timedelta(seconds=5)

    assert await undo_item_deletion(database, batch["_id"], user_id, item_id, now=later) is True
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.QUEUED.value
    assert "deletedAt" not in item
    assert "previousStatus" not in item
    assert item["updatedAt"] == later
    assert loaded["updatedAt"] == later


@pytest.mark.asyncio
async def test_submit_items_and_complete_batch_completes_only_when_all_submitted(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    submit = {"submittedProblemId": "prob-1", "success": True}
    # Mirror the real submit flow: only reserved, ready items are submitted.
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"], "userId": user_id, "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.READY.value}},
    )
    token, _reserved = await reserve_items_for_original_submit(
        database, batch["_id"], user_id, [item_id], now=NOW,
    )

    # Not all submitted (submit-failed) -> batch stays ACTIVE.
    result = await submit_items_and_complete_batch(
        database, batch["_id"], user_id,
        item_results=[{"itemId": item_id, "status": ItemState.SUBMIT_FAILED.value, "submit": submit}],
        reservation_token=token,
        now=NOW,
    )
    assert result["status"] == BatchState.ACTIVE.value
    loaded = await get_batch(database, batch["_id"], user_id)
    item = next(i for i in loaded["items"] if i["itemId"] == item_id)
    assert item["status"] == ItemState.SUBMIT_FAILED.value
    assert item["submit"] == submit
    assert item["updatedAt"] == NOW

    # All submitted -> batch COMPLETED: a retried submit re-reserves the
    # item (the first completion released the reservation).
    later = NOW + timedelta(seconds=5)
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"], "userId": user_id, "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.READY.value}},
    )
    token2, _reserved2 = await reserve_items_for_original_submit(
        database, batch["_id"], user_id, [item_id], now=later,
    )
    result = await submit_items_and_complete_batch(
        database, batch["_id"], user_id,
        item_results=[{"itemId": item_id, "status": ItemState.SUBMITTED.value, "submit": submit}],
        reservation_token=token2,
        now=later,
    )
    assert result["status"] == BatchState.COMPLETED.value
    assert result["updatedAt"] == later


# ---------------------------------------------------------------------------
# ValueError path tests for _load_batch_for_update (missing batch) and
# commit_image_boxes (missing image). All repository mutation functions that
# use _load_batch_for_update should raise the same ValueError for a
# non-existent batch.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_batch_raises_value_error(
    database: FakeDatabase, user_id: ObjectId
) -> None:
    missing_batch_id = ObjectId()

    with pytest.raises(ValueError, match="Batch not found"):
        await start_image_detection(
            database,
            missing_batch_id,
            user_id,
            "img-1",
            lease_until=NOW + timedelta(seconds=60),
            now=NOW,
        )

    with pytest.raises(ValueError, match="Batch not found"):
        await save_item_extraction_success(
            database, missing_batch_id, user_id, "item-1",
            crop={}, draft={}, extraction={}, lease_until=None, now=NOW,
        )

    with pytest.raises(ValueError, match="Batch not found"):
        await reset_item_for_retry(database, missing_batch_id, user_id, "item-1", now=NOW)

    with pytest.raises(ValueError, match="Batch not found"):
        await delete_batch_image(database, missing_batch_id, user_id, "img-1", now=NOW)

    with pytest.raises(ValueError, match="Batch not found"):
        await submit_items_and_complete_batch(
            database, missing_batch_id, user_id,
            item_results=[], reservation_token="unused", now=NOW,
        )


@pytest.mark.asyncio
async def test_commit_image_boxes_raises_image_not_found(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch = await create_batch(database, user_id, settings, now=NOW)

    with pytest.raises(ValueError, match="Image not found"):
        await commit_image_boxes(database, batch["_id"], user_id, "nonexistent", now=NOW)


# ---------------------------------------------------------------------------
# Legacy failure-kind backfill (#658).
# ---------------------------------------------------------------------------


def _legacy_variant_batch(mode: str) -> dict[str, Any]:
    """A failed variant item whose failures are all legacy content-tagged."""
    return {
        "_id": ObjectId(),
        "ingestionMode": mode,
        "items": [
            {
                "itemId": "item-1",
                "variation": {
                    "status": "failed",
                    "original": {
                        "text": "What is 2+2?",
                        "problemType": "short-answer",
                        "subject": "math",
                        "graphDsl": None,
                        "correctAnswer": "4",
                    },
                    "candidate": {
                        "text": "What is 3+5?",
                        "problemType": "short-answer",
                        "subject": "math",
                        "graphDsl": None,
                        "correctAnswer": "8",
                        "generator": {"provider": "fake", "model": "gen-model"},
                    },
                    "validation": {
                        "verdict": "fail",
                        "failures": [
                            {
                                "kind": "content",
                                "evidence": "modeCompliance: noncompliant - near template",
                            },
                            {
                                "kind": "content",
                                "evidence": "surfaceDivergence: insufficient - too similar",
                            },
                            {
                                "kind": "content",
                                "evidence": "not reproducible by the recompute",
                            },
                        ],
                        "reports": [
                            {
                                "validatorModel": {
                                    "provider": "fake",
                                    "model": "val-model",
                                },
                                "originalSolvedAnswer": "4",
                                "variantSolvedAnswer": "8",
                                "originalSolutionSummary": "sum",
                                "variantSolutionSummary": "sum",
                                "checks": {
                                    "originalWellPosed": {"category": "yes", "evidence": "ok"},
                                    "variantWellPosed": {"category": "yes", "evidence": "ok"},
                                    "coreKnowledge": {"category": "preserved", "evidence": "ok"},
                                    "solutionStructure": {"category": "preserved", "evidence": "ok"},
                                    "quantityRoles": {"category": "preserved", "evidence": "ok"},
                                    "difficultyShift": {"category": "comparable", "evidence": "ok"},
                                    "numericComplexityShift": {"category": "comparable", "evidence": "ok"},
                                    "representationShift": {"category": "none-or-nonmaterial", "evidence": "ok"},
                                    "modeCompliance": {"category": "noncompliant", "evidence": "near template"},
                                    "graphConsistency": {"category": "not-applicable", "evidence": "ok"},
                                    "dataChange": {"category": "changed", "evidence": "ok"},
                                    "surfaceDivergence": {"category": "insufficient", "evidence": "too similar"},
                                },
                                "answerComparisonOriginal": {"result": "equivalent", "evidence": "both 4"},
                                "answerComparisonVariant": {"result": "equivalent", "evidence": "both 8"},
                            }
                        ],
                    },
                },
            }
        ],
    }


@pytest.mark.asyncio
async def test_backfill_variation_failure_kinds_retags_legacy_content_entries() -> None:
    """Exact-evidence retag under the canonical mode (#658): judgment
    failures become check-kind; unreproducible entries keep their kind."""
    database = FakeDatabase()
    batch = _legacy_variant_batch("data-and-wording")
    database[INGESTION_BATCHES_COLLECTION].seed(batch)

    retagged = await backfill_variation_failure_kinds(database)

    assert retagged == 2
    stored = await database[INGESTION_BATCHES_COLLECTION].find_one(
        {"_id": batch["_id"]}
    )
    failures = stored["items"][0]["variation"]["validation"]["failures"]
    assert [failure["kind"] for failure in failures] == [
        "check",
        "check",
        "content",
    ]
    # Evidence strings and reports are untouched.
    assert [failure["evidence"] for failure in failures] == [
        "modeCompliance: noncompliant - near template",
        "surfaceDivergence: insufficient - too similar",
        "not reproducible by the recompute",
    ]
    assert (
        stored["items"][0]["variation"]["validation"]["reports"][0]["checks"][
            "modeCompliance"
        ]["category"]
        == "noncompliant"
    )


@pytest.mark.asyncio
async def test_backfill_variation_failure_kinds_is_idempotent() -> None:
    database = FakeDatabase()
    batch = _legacy_variant_batch("transfer-variant")
    database[INGESTION_BATCHES_COLLECTION].seed(batch)

    assert await backfill_variation_failure_kinds(database) == 2
    assert await backfill_variation_failure_kinds(database) == 0


@pytest.mark.asyncio
async def test_backfill_variation_failure_kinds_skips_malformed_records() -> None:
    """One malformed legacy record must not abort the startup backfill:
    it keeps its stored kinds while other batches still get retagged."""
    database = FakeDatabase()
    malformed = _legacy_variant_batch("transfer-variant")
    malformed["_id"] = "batch-malformed"
    # Candidate payload the variant model cannot parse.
    malformed["items"][0]["variation"]["candidate"] = {"text": 12345}
    good = _legacy_variant_batch("transfer-variant")
    database[INGESTION_BATCHES_COLLECTION].seed(malformed, good)

    assert await backfill_variation_failure_kinds(database) == 2

    stored = await database[INGESTION_BATCHES_COLLECTION].find_one(
        {"_id": "batch-malformed"}
    )
    failures = stored["items"][0]["variation"]["validation"]["failures"]
    assert [failure["kind"] for failure in failures] == [
        "content",
        "content",
        "content",
    ]


@pytest.mark.asyncio
async def test_backfill_variation_failure_kinds_ignores_non_variant_and_pass() -> None:
    database = FakeDatabase()
    batch = _legacy_variant_batch("transfer-variant")
    batch["ingestionMode"] = "original"
    pass_batch = _legacy_variant_batch("transfer-variant")
    pass_batch["items"][0]["variation"]["validation"] = {
        "verdict": "pass",
        "failures": [],
        "reports": [],
    }
    database[INGESTION_BATCHES_COLLECTION].seed(batch, pass_batch)

    assert await backfill_variation_failure_kinds(database) == 0


@pytest.mark.asyncio
async def test_extend_batch_expiry_slides_only_forward(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch = await create_batch(database, user_id, settings, now=NOW)
    original = (await get_batch(database, batch["_id"], user_id))["expiresAt"]

    # An earlier candidate never reduces an existing later expiry.
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=10), ttl_seconds=60
    )
    assert (await get_batch(database, batch["_id"], user_id))["expiresAt"] == original

    # Activity while still live slides the expiry to activity time + ttl.
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(minutes=30), ttl_seconds=3600
    )
    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded["expiresAt"] == NOW + timedelta(minutes=30, seconds=3600)


@pytest.mark.asyncio
async def test_extend_batch_expiry_never_resurrects_expired_batch(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch = await create_batch(database, user_id, settings, now=NOW)
    original = (await get_batch(database, batch["_id"], user_id))["expiresAt"]
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )

    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(hours=1), ttl_seconds=3600
    )

    loaded = await get_batch(database, batch["_id"], user_id)
    assert loaded["status"] == BatchState.EXPIRED.value
    assert loaded["expiresAt"] == original


@pytest.mark.asyncio
async def test_latest_expired_unfinished_batch_discrimination(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    batch = await create_batch(database, user_id, settings, now=NOW)

    def _expires_within(seconds: int) -> datetime:
        return NOW + timedelta(seconds=seconds)

    # Active and unexpired: not an expiration notice candidate.
    assert (
        await get_latest_expired_unfinished_batch_for_user(
            database, user_id, now=_expires_within(-1)
        )
        is None
    )

    # Active but past expiresAt (pre-cleanup) counts as expired.
    found = await get_latest_expired_unfinished_batch_for_user(
        database, user_id, now=_expires_within(86500)
    )
    assert found is not None and found["_id"] == batch["_id"]

    # Explicitly expired: candidate.
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value, "updatedAt": NOW}},
    )
    found = await get_latest_expired_unfinished_batch_for_user(
        database, user_id, now=_expires_within(86500)
    )
    assert found is not None and found["_id"] == batch["_id"]

    # User-closed batches (closedReason from #726) never notify.
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"closedReason": "abandoned"}},
    )
    assert (
        await get_latest_expired_unfinished_batch_for_user(
            database, user_id, now=_expires_within(86500)
        )
        is None
    )

    # Completed batches never notify.
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.COMPLETED.value, "closedReason": None}},
    )
    assert (
        await get_latest_expired_unfinished_batch_for_user(
            database, user_id, now=_expires_within(86500)
        )
        is None
    )

    # Deleted batches are skipped: an older expired unfinished batch notifies.
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"status": BatchState.EXPIRED.value}},
    )
    later_batch = await create_batch(database, user_id, settings, now=NOW + timedelta(hours=1))
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": later_batch["_id"]},
        {"$set": {"status": BatchState.DELETED.value, "updatedAt": NOW + timedelta(hours=2)}},
    )
    found = await get_latest_expired_unfinished_batch_for_user(
        database, user_id, now=_expires_within(172000)
    )
    assert found is not None and found["_id"] == batch["_id"]


@pytest.mark.asyncio
async def test_extend_batch_expiry_handles_production_bson_dates(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    """BSON-decoded naive-UTC expiresAt must not raise on comparison (#728)."""
    batch = await create_batch(database, user_id, settings, now=NOW)
    # Seed exactly what PyMongo decodes: a timezone-naive UTC datetime
    # (NOW + the fixture's 3600s default TTL).
    naive_expiry = datetime(2026, 1, 1, 13, 0)
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"expiresAt": naive_expiry}},
    )

    # Earlier candidate: unchanged (naive vs aware comparison must not raise).
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=10), ttl_seconds=60
    )
    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == naive_expiry

    # Activity while still live slides forward past the naive deadline.
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(minutes=30), ttl_seconds=3600
    )
    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == NOW + timedelta(minutes=30, seconds=3600)


@pytest.mark.asyncio
async def test_latest_expired_unfinished_batch_handles_production_bson_dates(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    """Active-batch expiry discrimination survives naive BSON dates (#728)."""
    batch = await create_batch(database, user_id, settings, now=NOW)
    await database[INGESTION_BATCHES_COLLECTION].update_one(
        {"_id": batch["_id"]},
        {"$set": {"expiresAt": datetime(2026, 1, 1, 13, 0)}},  # naive UTC
    )

    check_time = datetime(2026, 1, 1, 13, 0, tzinfo=UTC) + timedelta(seconds=1)
    found = await get_latest_expired_unfinished_batch_for_user(
        database, user_id, now=check_time
    )
    assert found is not None and found["_id"] == batch["_id"]

    unexpired = await get_latest_expired_unfinished_batch_for_user(
        database, user_id, now=NOW
    )
    assert unexpired is None


@pytest.mark.asyncio
async def test_extend_batch_expiry_is_atomic_forward_only(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    """The guarded write enforces live-only, forward-only renewal (#728)."""
    batch = await create_batch(database, user_id, settings, now=NOW)
    coll = database[INGESTION_BATCHES_COLLECTION]

    # A newer renewal lands first.
    newer_candidate = NOW + timedelta(hours=2)
    await coll.update_one(
        {"_id": batch["_id"]},
        {"$set": {"expiresAt": newer_candidate}},
    )

    # An out-of-order older renewal (candidate earlier than stored) must
    # match nothing and never shorten the deadline.
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=30), ttl_seconds=3600
    )
    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == newer_candidate

    # An overdue row still marked active is never revived by a renewal.
    overdue = NOW - timedelta(seconds=60)
    await coll.update_one(
        {"_id": batch["_id"], "status": BatchState.ACTIVE.value},
        {"$set": {"expiresAt": overdue}},
    )
    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW, ttl_seconds=3600
    )
    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == overdue


@pytest.mark.asyncio
async def test_worker_extraction_write_does_not_extend_expiry(
    database: FakeDatabase, user_id: ObjectId, settings: Settings
) -> None:
    """Background worker writes leave the deadline untouched (#728)."""
    batch, image, items = await _batch_with_items(database, user_id, settings)
    item_id = items[0]["itemId"]
    coll = database[INGESTION_BATCHES_COLLECTION]
    # A live deadline SHORTER than NOW + fixture TTL: a mistaken renewal
    # would move it to NOW + 3600 and this assertion would catch it.
    known_deadline = NOW + timedelta(seconds=30)
    await coll.update_one(
        {"_id": batch["_id"]}, {"$set": {"expiresAt": known_deadline}}
    )
    lease_until = NOW + timedelta(minutes=5)
    await coll.update_one(
        {"_id": batch["_id"], "items.itemId": item_id},
        {"$set": {"items.$.status": ItemState.EXTRACTING.value, "items.$.leaseUntil": lease_until}},
    )

    saved = await save_item_extraction_success(
        database, batch["_id"], user_id, item_id,
        crop={"bucket": "media", "objectKey": "users/u/crop.png"},
        draft={"text": "2+2=?"},
        extraction={"success": True, "model": "vlm-1"},
        lease_until=lease_until, now=NOW,
    )
    assert saved is True

    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == known_deadline


def test_is_batch_expired_is_inclusive_at_deadline() -> None:
    """expiresAt == now counts as expired for admission (#728)."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert is_batch_expired({"expiresAt": now}, now=now)
    assert is_batch_expired({"expiresAt": datetime(2026, 1, 1, 12, 0)}, now=now)
    assert not is_batch_expired(
        {"expiresAt": now + timedelta(seconds=1)}, now=now
    )


@pytest.mark.asyncio
async def test_extend_batch_expiry_overlapping_writes_keep_latest(
    database: FakeDatabase,
    user_id: ObjectId,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older renewal interleaved after a newer one cannot shorten (#728).

    The newer write completes fully before the older write proceeds —
    exactly the pause/resume overlap a non-atomic read/check/write loses.
    """
    batch = await create_batch(database, user_id, settings, now=NOW)
    coll = database[INGESTION_BATCHES_COLLECTION]
    real_update_one = coll.update_one
    newer_candidate = NOW + timedelta(seconds=60, hours=1)
    fired = {"once": False}

    async def overlapping_update_one(query, update, **kwargs):
        if not fired["once"]:
            fired["once"] = True
            # The newer renewal completes entirely first.
            await real_update_one(
                {
                    "_id": batch["_id"],
                    "userId": user_id,
                    "status": BatchState.ACTIVE.value,
                },
                {"$set": {"expiresAt": newer_candidate}},
            )
        return await real_update_one(query, update, **kwargs)

    monkeypatch.setattr(coll, "update_one", overlapping_update_one)

    await extend_batch_expiry(
        database, batch["_id"], user_id, now=NOW + timedelta(seconds=30), ttl_seconds=3600
    )

    stored = await get_batch(database, batch["_id"], user_id)
    assert stored["expiresAt"] == newer_candidate


def test_is_detection_lease_valid_normalizes_naive_bson_dates() -> None:
    """PyMongo-decoded leases (naive UTC) compare safely against now (#727)."""
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert is_detection_lease_valid(
        datetime(2026, 1, 1, 12, 1, tzinfo=UTC), now=now
    )
    assert is_detection_lease_valid(datetime(2026, 1, 1, 12, 1), now=now)
    assert not is_detection_lease_valid(
        datetime(2026, 1, 1, 11, 59, tzinfo=UTC), now=now
    )
    assert not is_detection_lease_valid(datetime(2026, 1, 1, 11, 59), now=now)
    # Legacy rows without a parsable lease never hold.
    assert not is_detection_lease_valid(None, now=now)
    assert not is_detection_lease_valid("soon", now=now)
