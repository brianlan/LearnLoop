from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol, cast

from pymongo import ASCENDING
from pymongo import AsyncMongoClient
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.database import AsyncDatabase

from app.infrastructure.config.settings import Settings, get_settings

Document = dict[str, Any]
AsyncMongoClientFactory = Callable[[str], AsyncMongoClient[Document]]

TAGS_COLLECTION = "tags"
SOLUTION_GENERATION_TASKS_COLLECTION = "solution_generation_tasks"
CANONICAL_SOLUTIONS_COLLECTION = "canonical_solutions"
COACHING_CONVERSATIONS_COLLECTION = "coaching_conversations"
FOLDERS_COLLECTION = "folders"
EXAM_GRADING_TASKS_COLLECTION = "exam_grading_tasks"


def _safe_get_collection(database: Any, name: str) -> Any | None:
    """Accommodates fake database test doubles that may not support item access."""
    try:
        return database[name]
    except (KeyError, TypeError, AttributeError):
        return None


class SupportsAsyncClose(Protocol):
    async def close(self) -> None: ...


class MongoClientAdapter:
    def __init__(
        self,
        settings: Settings | None = None,
        client_factory: AsyncMongoClientFactory = AsyncMongoClient,
    ) -> None:
        self._settings = settings or get_settings()
        self._client_factory = client_factory
        self._client: AsyncMongoClient[Document] | None = None

    def get_client(self) -> AsyncMongoClient[Document]:
        if self._client is None:
            self._client = self._client_factory(self._settings.mongodb_uri)
        return self._client

    def get_database(self) -> AsyncDatabase[Document]:
        return self.get_client().get_database(self._settings.mongodb_database)

    @asynccontextmanager
    async def lifecycle(self) -> AsyncIterator[AsyncMongoClient[Document]]:
        client = self.get_client()
        try:
            yield client
        finally:
            await self.aclose()

    @asynccontextmanager
    async def start_session(self) -> AsyncIterator[AsyncClientSession]:
        async with self.get_client().start_session() as session:
            yield session

    async def aclose(self) -> None:
        if self._client is not None:
            await cast(SupportsAsyncClose, self._client).close()
            self._client = None


_default_adapter: MongoClientAdapter | None = None


def get_mongo_adapter(settings: Settings | None = None) -> MongoClientAdapter:
    global _default_adapter

    if settings is None:
        if _default_adapter is None:
            _default_adapter = MongoClientAdapter()
        return _default_adapter

    return MongoClientAdapter(settings=settings)


def get_client(settings: Settings | None = None) -> AsyncMongoClient[Document]:
    return get_mongo_adapter(settings).get_client()


def get_database(settings: Settings | None = None) -> AsyncDatabase[Document]:
    return get_mongo_adapter(settings).get_database()


async def ensure_database_setup(database: AsyncDatabase[Document]) -> None:
    try:
        existing_collections = set(await database.list_collection_names())
    except AttributeError:
        existing_collections = set()

    from app.infrastructure.ingestion.repository import (
        INGESTION_BATCHES_COLLECTION,
        INGESTION_BATCH_OWNERS_COLLECTION,
        ensure_batch_indexes,
    )

    for collection_name in (
        SOLUTION_GENERATION_TASKS_COLLECTION,
        CANONICAL_SOLUTIONS_COLLECTION,
        COACHING_CONVERSATIONS_COLLECTION,
        FOLDERS_COLLECTION,
        INGESTION_BATCHES_COLLECTION,
        INGESTION_BATCH_OWNERS_COLLECTION,
        EXAM_GRADING_TASKS_COLLECTION,
    ):
        if collection_name not in existing_collections and hasattr(database, "create_collection"):
            await database.create_collection(collection_name)

    create_exam_grading_task_index = getattr(database[EXAM_GRADING_TASKS_COLLECTION], "create_index", None)
    if callable(create_exam_grading_task_index):
        await create_exam_grading_task_index(
            [("examId", ASCENDING)],
            unique=True,
            name="exam_grading_task_exam_unique",
        )

    create_index = getattr(database[TAGS_COLLECTION], "create_index", None)
    if callable(create_index):
        await create_index(
            [("userId", ASCENDING), ("name", ASCENDING)],
            unique=True,
            name="user_tag_unique",
        )

    create_coaching_index = getattr(database[COACHING_CONVERSATIONS_COLLECTION], "create_index", None)
    if callable(create_coaching_index):
        await create_coaching_index(
            [("problem_id", ASCENDING), ("user_id", ASCENDING)],
            unique=True,
            name="problem_user_conversation_unique",
        )

    # Folder indexes: user lookup and sibling uniqueness (case-insensitive via collation)
    create_folder_user_parent_index = getattr(database[FOLDERS_COLLECTION], "create_index", None)
    if callable(create_folder_user_parent_index):
        await create_folder_user_parent_index(
            [("userId", ASCENDING), ("parentId", ASCENDING), ("name", ASCENDING)],
            unique=True,
            name="user_parent_folder_unique",
            collation={"locale": "en", "strength": 2},  # case-insensitive
        )

    # Attempt-history lookup indexes (non-unique): practice attempts by user/problem/time,
    # and submitted exams by user/state/submission time.
    create_practice_attempt_index = getattr(database["practice_attempts"], "create_index", None)
    if callable(create_practice_attempt_index):
        await create_practice_attempt_index(
            [("userId", ASCENDING), ("problemId", ASCENDING), ("createdAt", ASCENDING)],
            name="user_problem_time",
        )
    create_exam_history_index = getattr(database["exams"], "create_index", None)
    if callable(create_exam_history_index):
        await create_exam_history_index(
            [("userId", ASCENDING), ("state", ASCENDING), ("submittedAt", ASCENDING)],
            name="user_state_submitted_time",
        )

    # Problem-variant sessions (issue #685): at most one live (non-submitted,
    # non-discarded) session per (problem, user). The partial filter keeps
    # history rows free; concurrent second creates hit the unique index and
    # surface as 409.
    from app.infrastructure.problem_variants.repository import (
        PROBLEM_VARIANT_SESSIONS_COLLECTION,
    )

    if (
        PROBLEM_VARIANT_SESSIONS_COLLECTION not in existing_collections
        and hasattr(database, "create_collection")
    ):
        await database.create_collection(PROBLEM_VARIANT_SESSIONS_COLLECTION)
    create_variant_session_index = getattr(
        database[PROBLEM_VARIANT_SESSIONS_COLLECTION], "create_index", None
    )
    if callable(create_variant_session_index):
        await create_variant_session_index(
            [("problemId", ASCENDING), ("userId", ASCENDING)],
            unique=True,
            name="problem_user_active_session_unique",
            partialFilterExpression={"submit": None, "discardedAt": None},
        )

    await ensure_batch_indexes(database)


@asynccontextmanager
async def mongo_client_lifecycle(
    settings: Settings | None = None,
) -> AsyncIterator[AsyncMongoClient[Document]]:
    adapter = get_mongo_adapter(settings)
    async with adapter.lifecycle() as client:
        yield client
