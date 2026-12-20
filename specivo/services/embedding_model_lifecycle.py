"""Replacing the embedding model: register, backfill, check, activate, and later drop the old one.

A model row is in one of three states (``embedding_models.state``)::

    register --> building --activate--> active --(another model activated)--> retired
                    ^                                                            |
                    +----------------------------rebuild-------------------------+
    building and retired rows can be dropped (the row goes with its vectors).

- **building**: registered with the fingerprint of its files and vector
  partitions without indexes. Every new or changed chunk is embedded for it
  as well as for the default model (``embedding_service.write_targets``), and
  a backfill embeds the existing chunks; at its end the indexes are built
  concurrently and the document vectors computed (:func:`finish_backfill`).
  Search never reads it.
- **active**: the default model, the only one search reads. At most one.
- **retired**: replaced by an activation. Not written any more; its vectors
  stay for ``EMBEDDING_RETIRED_DROP_AFTER_DAYS`` so the replacement can be
  rolled back (:func:`rebuild`, a backfill of what changed since, then
  :func:`activate`), then a daily task drops it (:func:`drops_due`).

:func:`activate` switches search in one transaction: the old default is
retired and the new model becomes the default when it commits. A search reads
the default row once and ranks that model's partition only, so no query ever
compares vectors of two models; one that started before the commit still
finds the old partition, which stays until the drop. Accepted and dismissed
suggested links are copied to the new model, so a dismissed pair is not
suggested again.

Every step is audited: ``embedding_model_registered``, ``_activated``,
``_retired``, ``_rebuilt``; drops by :mod:`specivo.services.embedding_model_drop`.
Only administrators reach these functions (the admin API and the command line).
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.vector_partitions import VectorStorageError, check_dimensions
from specivo.models.search import MODEL_ACTIVE, MODEL_BUILDING, MODEL_RETIRED, EmbeddingModel, SearchChunk
from specivo.search import vectors
from specivo.services import embedding_fingerprint
from specivo.services.audit_principal import principal_details
from specivo.services.embedding_fingerprint import FilesState
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from specivo.models.user import User

logger = logging.getLogger(__name__)

#: Providers a model can be registered with. Only the local ONNX runtime runs real models; the tests
#: add ``mock``.
REGISTERABLE_PROVIDERS: tuple[str, ...] = ("local",)

_audit = SecurityAuditService()


@dataclass(frozen=True)
class Registration:
    """What an administrator gives to register a model."""

    name: str
    model_name: str
    dimensions: int
    provider: str = "local"
    passage_prefix: str | None = None
    query_prefix: str | None = None


@dataclass
class BuildCheck:
    """Whether a model being built may be activated, and why not."""

    model_id: int
    state: str
    files: str
    indexes: dict[str, bool]
    chunks_total: int
    chunks_missing: int
    problems: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.problems

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {"ready": self.ready}


def _conflict(code: str, message: str, details: dict[str, Any] | None = None) -> AppError:
    return AppError(code=code, message=message, status_code=409, details=details)


def actor_details(actor: User | None) -> dict[str, Any]:
    """What an audit row says about who acted: the key's principal, or ``cli`` for the command line."""
    return principal_details(actor) if actor is not None else {"cli": True}


async def _log(
    session: AsyncSession,
    event: AuditEvent,
    model: EmbeddingModel,
    actor: User | None,
    **extra: Any,
) -> None:
    details = {"model_id": model.id, "model_name": model.name, "fingerprint": model.fingerprint, **extra}
    await _audit.log_event(
        session,
        event,
        user_id=actor.id if actor is not None else None,
        resource_type="embedding_model",
        resource_id=model.id,
        details=details | actor_details(actor),
    )


async def get_model(session: AsyncSession, model_id: int, *, for_update: bool = False) -> EmbeddingModel:
    """The model *model_id*, or 404."""
    stmt = select(EmbeddingModel).where(EmbeddingModel.id == model_id)
    model = (await session.execute(stmt.with_for_update() if for_update else stmt)).scalar_one_or_none()
    if model is None:
        raise NotFoundError(f"Embedding model {model_id} not found")
    return model


#: The unique indexes a concurrent registration or rebuild can hit after the checks passed, and their 409 code.
_UNIQUE_CODES = {
    "uq_embedding_models_single_building": "embedding_model_building_exists",
    "embedding_models_name_key": "embedding_model_name_taken",
}


async def _flush_or_conflict(session: AsyncSession) -> None:
    """Flush; a concurrent registration or rebuild that won the race becomes the same 409 the checks give."""
    try:
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        text_ = str(exc.orig)
        code = next((code for name, code in _UNIQUE_CODES.items() if name in text_), None)
        if code is None:
            raise
        raise _conflict(
            code, "Another registration or rebuild changed the models at the same time; try again"
        ) from None


async def _building_model(session: AsyncSession) -> EmbeddingModel | None:
    return await session.scalar(select(EmbeddingModel).where(EmbeddingModel.state == MODEL_BUILDING))


async def _validate_registration(session: AsyncSession, reg: Registration) -> str:
    """Refuse what cannot be registered; the fingerprint of the files otherwise."""
    if reg.provider not in REGISTERABLE_PROVIDERS:
        raise AppError(
            code="embedding_provider_unsupported",
            message=f"Provider {reg.provider!r} is not supported; only the local ONNX runtime is",
            status_code=422,
        )
    try:
        check_dimensions(reg.dimensions)
    except VectorStorageError as exc:
        raise AppError(code="embedding_model_too_large", message=str(exc), status_code=422) from exc
    if await session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.name == reg.name)) is not None:
        raise _conflict("embedding_model_name_taken", f"An embedding model named {reg.name} already exists")
    if (building := await _building_model(session)) is not None:
        raise _conflict(
            "embedding_model_building_exists",
            f"Embedding model {building.name} is already being built; activate or drop it first",
        )
    fingerprint = await embedding_fingerprint.compute_async(reg.provider, reg.model_name, reg.dimensions)
    if fingerprint is None:
        raise _conflict(
            "embedding_model_files_missing",
            f"The files of {reg.model_name} are not in data/models: put {reg.model_name}.onnx and tokenizer.json "
            f"in data/models/{reg.model_name}/",
        )
    same = await session.scalar(
        select(EmbeddingModel.name).where(
            EmbeddingModel.fingerprint == fingerprint, EmbeddingModel.state != MODEL_RETIRED
        )
    )
    if same is not None:
        raise _conflict("embedding_model_files_registered", f"These files are already registered as {same}")
    return fingerprint


async def register(session: AsyncSession, reg: Registration, actor: User | None) -> EmbeddingModel:
    """Register a model as ``building`` with the fingerprint of its files and audit it; the caller commits.

    Its vector storage is created afterwards, in a transaction of its own
    (:func:`create_storage`): creating it locks content writes until it commits.
    """
    fingerprint = await _validate_registration(session, reg)
    model = EmbeddingModel(
        name=reg.name,
        provider=reg.provider,
        model_name=reg.model_name,
        dimensions=reg.dimensions,
        passage_prefix=reg.passage_prefix,
        query_prefix=reg.query_prefix,
        state=MODEL_BUILDING,
        is_default=False,
        fingerprint=fingerprint,
    )
    session.add(model)
    await _flush_or_conflict(session)
    await _log(session, AuditEvent.EMBEDDING_MODEL_REGISTERED, model, actor, dimensions=reg.dimensions)
    return model


async def create_storage(session: AsyncSession, model: EmbeddingModel) -> None:
    """Create a model's vector partitions, without indexes while it is being built, and commit."""
    await vectors.ensure_model_storage_with_retries(session, model, defer_index=model.state == MODEL_BUILDING)
    await session.commit()


async def register_with_storage(session: AsyncSession, reg: Registration, actor: User | None) -> EmbeddingModel:
    """:func:`register`, commit, then :func:`create_storage`; commits.

    A building model is a write target, so one left without storage would
    break indexing for every model. When the storage cannot be created (the
    tables stayed busy, the request was cancelled) the row is deleted again
    and the error raised: register again later.
    """
    model = await register(session, reg, actor)
    await session.commit()
    try:
        await create_storage(session, model)
    except BaseException:
        await session.rollback()
        await session.execute(delete(EmbeddingModel).where(EmbeddingModel.id == model.id))
        await session.commit()
        raise
    return model


async def chunks_missing(session: AsyncSession, model_id: int) -> int:
    """How many chunks have no embedding for *model_id*."""
    stmt = select(func.count()).select_from(SearchChunk).where(vectors.lacks_embedding(model_id))
    return int(await session.scalar(stmt) or 0)


async def check(session: AsyncSession, model: EmbeddingModel) -> BuildCheck:
    """Whether *model* may be activated: being built, its files its own, both indexes valid, every chunk embedded."""
    files = await embedding_fingerprint.files_state_async(model)
    indexes = await vectors.model_indexes_valid(session, model.id)
    total = int(await session.scalar(select(func.count()).select_from(SearchChunk)) or 0)
    missing = await chunks_missing(session, model.id)
    result = BuildCheck(model.id, model.state, files.value, indexes, total, missing)
    from specivo.services import embedding_model_drop

    if model.state != MODEL_BUILDING:
        result.problems.append("not_building")
    if await embedding_model_drop.is_dropping(session, model.id):
        result.problems.append("dropping")
    if files is not FilesState.OK:
        result.problems.append(f"files_{files.value}")
    if not all(indexes.values()):
        result.problems.append("index_missing")
    if missing:
        result.problems.append("chunks_missing")
    return result


async def _copy_decided_suggestions(session: AsyncSession, old_id: int, new_id: int) -> int:
    """Copy *old_id*'s accepted and dismissed suggested links to *new_id*; how many were copied."""
    result = await session.execute(
        text(
            "INSERT INTO entity_suggestions (project_id, model_id, source_issue_id, source_wiki_page_id,"
            " target_issue_id, target_wiki_page_id, score, status, decided_by_id, decided_at,"
            " decided_via_api_key_id, decided_on_behalf_of_id, created_at)"
            " SELECT project_id, :new_id, source_issue_id, source_wiki_page_id, target_issue_id,"
            " target_wiki_page_id, score, status, decided_by_id, decided_at, decided_via_api_key_id,"
            " decided_on_behalf_of_id, created_at FROM entity_suggestions"
            " WHERE model_id = :old_id AND status <> 'suggested'"
            " ON CONFLICT (model_id, source_issue_id, source_wiki_page_id, target_issue_id, target_wiki_page_id)"
            " DO UPDATE SET status = EXCLUDED.status, decided_by_id = EXCLUDED.decided_by_id,"
            " decided_at = EXCLUDED.decided_at, decided_via_api_key_id = EXCLUDED.decided_via_api_key_id,"
            " decided_on_behalf_of_id = EXCLUDED.decided_on_behalf_of_id"
            " WHERE entity_suggestions.status = 'suggested'"
        ),
        {"old_id": old_id, "new_id": new_id},
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def activate(
    session: AsyncSession, model_id: int, actor: User | None
) -> tuple[EmbeddingModel, EmbeddingModel | None]:
    """Make the model being built the default and retire the old one, in the caller's transaction.

    Locks both rows, runs :func:`check` again (409 ``embedding_model_not_ready``
    with its result otherwise), copies the old model's decided suggestions and
    audits both changes. Search switches when the caller commits. Returns the
    new and the retired model. After the commit, call :func:`after_activate`.
    """
    rows = (
        await session.execute(
            select(EmbeddingModel)
            .where(or_(EmbeddingModel.id == model_id, EmbeddingModel.is_default.is_(True)))
            .order_by(EmbeddingModel.id)
            .with_for_update()
        )
    ).scalars()
    by_id = {row.id: row for row in rows}
    model = by_id.pop(model_id, None)
    if model is None:
        raise NotFoundError(f"Embedding model {model_id} not found")
    previous = next(iter(by_id.values()), None)
    result = await check(session, model)
    if not result.ready:
        raise _conflict(
            "embedding_model_not_ready",
            f"Embedding model {model.name} cannot be activated: {', '.join(result.problems)}",
            result.as_dict(),
        )
    now = datetime.now(UTC)
    if previous is not None:
        previous.is_default = False
        previous.state = MODEL_RETIRED
        previous.retired_at = now
        await session.flush()  # free the single-default and single-active slots first
    model.state = MODEL_ACTIVE
    model.is_default = True
    model.activated_at = now
    model.retired_at = None
    await session.flush()
    copied = 0
    if previous is not None:
        copied = await _copy_decided_suggestions(session, previous.id, model.id)
    await _log(
        session,
        AuditEvent.EMBEDDING_MODEL_ACTIVATED,
        model,
        actor,
        previous_model_id=previous.id if previous else None,
        suggestions_copied=copied,
    )
    if previous is not None:
        await _log(session, AuditEvent.EMBEDDING_MODEL_RETIRED, previous, actor, replaced_by=model.id)
    return model, previous


async def after_activate(session: AsyncSession, model_id: int) -> int:
    """Queue the suggested links of every project for the new default; how many projects were queued."""
    from specivo.services.link_suggestion_service import dispatch_compute, projects_with_vectors_or_embeddings

    projects = await projects_with_vectors_or_embeddings(session, model_id)
    for project_id in projects:
        dispatch_compute(project_id=project_id)
    return len(projects)


async def rebuild(session: AsyncSession, model_id: int, actor: User | None) -> EmbeddingModel:
    """Make a retired model ``building`` again (to roll a replacement back); the caller commits.

    New chunks are written for it again; a backfill embeds those written while
    it was retired, then it can be activated. Refused while it is being dropped,
    while another model is being built, and when its files changed.
    """
    from specivo.services import embedding_model_drop

    model = await get_model(session, model_id, for_update=True)
    if model.state != MODEL_RETIRED:
        raise _conflict("embedding_model_not_retired", f"Embedding model {model.name} is {model.state}, not retired")
    if await embedding_model_drop.is_dropping(session, model.id):
        raise _conflict("embedding_model_dropping", f"Embedding model {model.name} is being dropped")
    if (building := await _building_model(session)) is not None:
        raise _conflict(
            "embedding_model_building_exists",
            f"Embedding model {building.name} is already being built; activate or drop it first",
        )
    if model.fingerprint is None:
        raise _conflict(
            "embedding_model_unfingerprinted",
            f"Embedding model {model.name} has no fingerprint, so its vectors cannot be matched to its files;"
            " register the files as a new model instead",
        )
    files = await embedding_fingerprint.files_state_async(model)
    if files is not FilesState.OK:
        raise _conflict(f"embedding_model_files_{files.value}", f"The files of {model.name} are {files.value}")
    model.state = MODEL_BUILDING
    model.retired_at = None
    await _flush_or_conflict(session)
    # Its document vectors are stale: without its indexes the check fails until a backfill has
    # refreshed them and built the indexes again.
    await vectors.drop_model_indexes(session, model.id)
    await _log(session, AuditEvent.EMBEDDING_MODEL_REBUILT, model, actor)
    return model


async def refuse_backfill(session: AsyncSession, model: EmbeddingModel) -> None:
    """Raise 409 when *model* must not be backfilled: being dropped, or retired (rebuild it first)."""
    from specivo.services import embedding_model_drop

    if await embedding_model_drop.is_dropping(session, model.id):
        raise _conflict(
            "embedding_model_dropping",
            f"Embedding model {model.name} is being dropped; it cannot be backfilled.",
            {"drop": await embedding_model_drop.status(session, model.id)},
        )
    if model.state == MODEL_RETIRED:
        raise _conflict(
            "embedding_model_retired",
            f"Embedding model {model.name} is retired; rebuild it before a backfill.",
        )


async def prepare_backfill(session: AsyncSession, model_id: int) -> bool:
    """Create *model_id*'s vector storage (committed on its own); False (logged) when it must not be backfilled.

    Not when it is gone, being dropped (its partitions may be half gone:
    writing would bring them back), retired, or cannot run here. A model being
    built gets partitions without indexes; the default gets its indexes.
    Creating storage stops content writes until it commits, so it is not done
    in the backfill's own transactions.
    """
    from specivo.services import embedding_model_drop
    from specivo.services.embedding_service import EmbeddingService

    model = await session.get(EmbeddingModel, model_id)
    if model is None:
        logger.error("Embedding model %d not found for backfill", model_id)
        return False
    if await embedding_model_drop.is_dropping(session, model_id) or model.state == MODEL_RETIRED:
        logger.info("Embedding model %s is %s; not backfilling it", model.name, "retired or being dropped")
        return False
    if not EmbeddingService().is_model_usable(model):
        logger.warning("Embedding model %s cannot run here (files missing or changed); nothing embedded", model.name)
        return False
    await create_storage(session, model)
    return True


async def finish_backfill(engine: AsyncEngine, session: AsyncSession, model_id: int, written: int) -> None:
    """What follows a completed backfill of *model_id*.

    A model being built: its document vectors computed for every project (into
    partitions without an index, the fast way), then its HNSW indexes built
    concurrently, then the statistics. The default model: the statistics, and
    the suggested links of every project recomputed (every vector may have moved).
    A retired or missing model: nothing.
    """
    from specivo.services.link_suggestion_service import (
        dispatch_compute,
        projects_with_vectors_or_embeddings,
        refresh_vectors,
    )

    model = await session.get(EmbeddingModel, model_id)
    if model is None or model.state == MODEL_RETIRED:
        return
    projects = await projects_with_vectors_or_embeddings(session, model_id)
    if model.state == MODEL_BUILDING:
        for project_id in projects:
            await refresh_vectors(session, model_id, project_id=project_id)
            await session.commit()
        built = await vectors.build_model_indexes(engine, model)
        logger.info("Built the vector indexes of embedding model %s: %s", model.name, ", ".join(built) or "none")
    if written or model.state == MODEL_BUILDING:
        # The parents' statistics feed the join estimates; nothing else refreshes them.
        await vectors.analyze(session)
        await session.commit()
    if model.is_default:
        for project_id in projects:
            dispatch_compute(project_id=project_id)


def drop_after() -> timedelta | None:
    """How long a retired model keeps its vectors, or None when they are never dropped on their own."""
    days = get_settings().embedding_retired_drop_after_days
    return timedelta(days=days) if days > 0 else None


async def drops_due(session: AsyncSession, now: datetime | None = None) -> list[EmbeddingModel]:
    """Retired models past the grace period that are not being dropped yet."""
    from specivo.services import embedding_model_drop

    grace = drop_after()
    if grace is None:
        return []
    cutoff = (now or datetime.now(UTC)) - grace
    candidates = (
        await session.execute(
            select(EmbeddingModel)
            .where(
                EmbeddingModel.state == MODEL_RETIRED,
                EmbeddingModel.retired_at.is_not(None),
                EmbeddingModel.retired_at < cutoff,
            )
            .order_by(EmbeddingModel.id)
        )
    ).scalars()
    dropping = await embedding_model_drop.dropping_ids(session)
    return [model for model in candidates if model.id not in dropping]


async def fill_missing_fingerprints(session: AsyncSession) -> list[str]:
    """Store the fingerprint of every model that has none and whose files are here; the names filled. Commits.

    Rows from before fingerprints existed get theirs at the first start of the
    worker that holds the files. A retired row is left alone: its files may
    already be gone or replaced.
    """
    rows = (
        await session.execute(
            select(EmbeddingModel).where(EmbeddingModel.fingerprint.is_(None), EmbeddingModel.state != MODEL_RETIRED)
        )
    ).scalars()
    filled: list[str] = []
    for model in rows:
        value = embedding_fingerprint.compute_for(model)
        if value is not None:
            model.fingerprint = value
            filled.append(model.name)
    if filled:
        await session.commit()
        logger.info("Stored the fingerprint of embedding model(s): %s", ", ".join(filled))
    return filled


# ---------------------------------------------------------------------------
# Backfill runs (the admin API and the command line)
# ---------------------------------------------------------------------------


def task_state(task_id: str) -> str:
    """The Celery state of *task_id* (``PENDING`` when unknown)."""
    from celery.result import AsyncResult

    from specivo.tasks import celery_app

    return str(AsyncResult(task_id, app=celery_app).state)


async def backfill_status(session: AsyncSession, model_id: int) -> dict[str, Any]:
    """The run lock's holder (the task running now, if any) and the backfill job's durable progress."""
    from specivo.core.locks import FINISHED_TASK_STATES, LockUnavailableError, TokenLock
    from specivo.core.redis import get_redis
    from specivo.services import maintenance_jobs
    from specivo.services.embedding_service import backfill_lock_key

    task_id: str | None = None
    lock_unavailable = False
    try:
        task_id = await TokenLock(await get_redis(), backfill_lock_key(model_id)).holder()
    except LockUnavailableError:
        lock_unavailable = True
    state = task_state(task_id) if task_id else "IDLE"
    return {
        "task_id": task_id,
        "state": state,
        "running": bool(task_id) and state not in FINISHED_TASK_STATES,
        "lock_unavailable": lock_unavailable,
        "job": await maintenance_jobs.describe(
            session, maintenance_jobs.JOB_EMBEDDING_BACKFILL, maintenance_jobs.model_scope(model_id)
        ),
    }


async def start_backfill(
    session: AsyncSession,
    model: EmbeddingModel,
    actor: User,
    *,
    restart: bool = False,
) -> dict[str, Any]:
    """Queue the backfill of *model* under its Redis run lock and audit it; the run's ids.

    409 when it is being dropped, retired, cannot run here (files missing or
    changed) or already being backfilled; 503 when the lock or the queue is away.
    """
    import uuid

    from specivo.core.locks import LockUnavailableError, TokenLock, acquire_run_lock
    from specivo.core.redis import get_redis
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL, EmbeddingService, backfill_lock_key
    from specivo.tasks.embeddings import backfill_model_embeddings

    await refuse_backfill(session, model)
    if not EmbeddingService().is_model_usable(model):
        raise _conflict(
            "embedding_model_unavailable",
            f"Embedding model {model.name} cannot run: its files are missing from data/models, are not the "
            "files it was registered with, or its provider is not supported",
        )
    task_id = str(uuid.uuid4())
    lock = TokenLock(await get_redis(), backfill_lock_key(model.id))
    try:
        acquired = await acquire_run_lock(lock, task_id, EMBED_BACKFILL_LOCK_TTL, task_state)
    except LockUnavailableError as exc:
        raise AppError(
            code="lock_unavailable",
            message="Cannot start a backfill right now: the run lock is unavailable. Try again later.",
            status_code=503,
        ) from exc
    if not acquired:
        raise _conflict(
            "embedding_backfill_running",
            f"A backfill of embedding model {model.name} is already running.",
            await backfill_status(session, model.id),
        )
    try:
        backfill_model_embeddings.apply_async(
            args=[model.id, restart], kwargs={"requested_by_id": actor.id}, task_id=task_id
        )
    except Exception as exc:
        await lock.release(task_id)
        raise AppError(
            code="queue_unavailable",
            message="Cannot start a backfill right now: the task queue is unavailable.",
            status_code=503,
        ) from exc
    await _audit.log_event(
        session,
        AuditEvent.EMBEDDING_BACKFILL_STARTED,
        user_id=actor.id,
        resource_type="embedding_model",
        resource_id=model.id,
        details={"model_id": model.id, "model_name": model.name, "task_id": task_id, "restart": restart}
        | principal_details(actor),
    )
    return {"status": "backfill_started", "model_id": model.id, "task_id": task_id}
