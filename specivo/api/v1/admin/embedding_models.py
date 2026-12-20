"""Admin API for embedding model management.

Only the bundled local model, registered by the seed command, can run, so the
API cannot register models: it lists them, retires (deletes) one and starts a
backfill. Retiring runs as a task (``specivo.services.embedding_model_retire``):
the ``DELETE`` answers 202 and ``.../retire/status/`` follows it.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.locks import LockUnavailableError, TokenLock, acquire_run_lock
from specivo.core.redis import get_redis
from specivo.models.maintenance_job import JOB_DONE
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.services.audit_principal import principal_details
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

router = APIRouter(tags=["admin"])
_audit = SecurityAuditService()


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class EmbeddingModelOut(BaseModel):
    id: int
    name: str
    provider: str
    model_name: str
    dimensions: int
    is_default: bool
    passage_prefix: str | None = None
    query_prefix: str | None = None
    #: A retire was asked and has not finished (running, or failed: ``DELETE`` again to retry).
    retiring: bool = False

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/admin/embedding-models/", response_model=list[EmbeddingModelOut])
async def list_embedding_models(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[EmbeddingModelOut]:
    """List all registered embedding models (admin only), each saying whether it is being retired."""
    from specivo.services import embedding_model_retire

    result = await db.execute(select(EmbeddingModel).order_by(EmbeddingModel.id))
    retiring = await embedding_model_retire.retiring_ids(db)
    return [
        EmbeddingModelOut.model_validate(model).model_copy(update={"retiring": model.id in retiring})
        for model in result.scalars().all()
    ]


@router.delete("/admin/embedding-models/{model_id}/", status_code=202)
async def delete_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Retire an embedding model: its vectors are dropped and the model deleted, in the background (admin only).

    Answers 202 with the retire's status; follow it at ``.../retire/status/``
    (``job.state`` ``done`` once the model is gone). The vector partitions are
    detached concurrently, so searches and writes carry on; a busy table makes
    the task try again later. Refused with 409 for the default model and while
    a backfill of the model runs. Asked again while a retire runs, it answers
    with that retire's status; after a failed one, or a running one whose task
    was lost (``stale``), it starts it again. The request is audited
    (``embedding_model_retire_requested``), and so is how the task ends.
    """
    from specivo.services import embedding_model_retire
    from specivo.tasks.vector_storage import retire_embedding_model

    model = await _model_or_404(db, model_id)
    embedding_model_retire.refuse_default(model)
    if (await _backfill_status(db, model_id))["running"]:
        raise AppError(
            code="embedding_backfill_running",
            message=f"A backfill of embedding model {model.name} is running; retire it once that is done.",
            status_code=409,
        )
    current = await _retire_status(db, model_id)
    if current["running"]:
        return current

    task_id = str(uuid.uuid4())
    restarted = current["job"] is not None and current["job"]["state"] != JOB_DONE
    await embedding_model_retire.request(db, model, current_user, task_id, restarted=restarted)
    await db.commit()
    try:
        retire_embedding_model.apply_async(args=[model_id], task_id=task_id)
    except Exception as exc:
        await embedding_model_retire.fail_request(db, model_id, task_id, exc)
        await db.commit()
        raise AppError(
            code="queue_unavailable",
            message="Cannot retire the model right now: the task queue is unavailable.",
            status_code=503,
        ) from exc
    return await _retire_status(db, model_id)


@router.get("/admin/embedding-models/{model_id}/retire/status/")
async def retire_model_status(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """How the retire of a model stands (``job``: steps done, state, error); 404 when neither model nor retire exist."""
    status = await _retire_status(db, model_id)
    if status["job"] is None and not status["exists"]:
        raise NotFoundError(f"Embedding model {model_id} not found")
    return status


async def _retire_status(db: AsyncSession, model_id: int) -> dict:
    """Whether the model still exists, whether its retire task is running, and the retire job's progress.

    ``stale``: the job says running but its task is gone (``DELETE`` again starts it anew).
    """
    from specivo.core.locks import FINISHED_TASK_STATES
    from specivo.models.maintenance_job import JOB_RUNNING
    from specivo.services import embedding_model_retire

    job = await embedding_model_retire.status(db, model_id)
    task_id = job["task_id"] if job else None
    state = _task_state(task_id) if task_id else "IDLE"
    stale = embedding_model_retire.is_stale(job, state)
    exists = await db.scalar(select(EmbeddingModel.id).where(EmbeddingModel.id == model_id)) is not None
    running = job is not None and job["state"] == JOB_RUNNING and state not in FINISHED_TASK_STATES and not stale
    return {
        "model_id": model_id,
        "exists": exists,
        "task_id": task_id,
        "state": state,
        "running": running,
        "stale": stale,
        "job": job,
    }


@router.post("/admin/embedding-models/{model_id}/backfill/", status_code=202)
async def backfill_model(
    model_id: int,
    request: Request,
    reembed: bool = Query(
        False, description="Recompute the embedding of every chunk, not only of chunks that have none."
    ),
    restart: bool = Query(
        False,
        description="Start from the first chunk. By default a backfill that did not finish, "
        "asked with the same reembed, resumes after its last committed batch.",
    ),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Embed existing chunks with this model in the background (admin only).

    By default only chunks without an embedding for the model are embedded.
    With ``reembed=true`` every chunk is embedded again and its vector replaced
    in place, for example after the model files were replaced. Chunk text is
    kept in step with content as it is saved, so it needs no rebuilding here;
    the ``backfill_embeddings`` command also rebuilds chunks.

    Runs as a task on the embedding queue, in batches committed one by one;
    follow it at ``.../backfill/status/``. Answers 409 when the model cannot
    run, because its files are missing or its provider is not supported, and
    when a backfill of the model is already running. The start is audited
    (``embedding_backfill_started``).
    """
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL, EmbeddingService, backfill_lock_key
    from specivo.tasks.embeddings import backfill_model_embeddings

    model = await _model_or_404(db, model_id)
    from specivo.services import embedding_model_retire

    if await embedding_model_retire.is_retiring(db, model_id):
        raise AppError(
            code="embedding_model_retiring",
            message=f"Embedding model {model.name} is being retired; it cannot be backfilled.",
            status_code=409,
            details={"retire": await embedding_model_retire.status(db, model_id)},
        )
    if not EmbeddingService().is_model_usable(model):
        raise AppError(
            code="embedding_model_unavailable",
            message=(
                f"Embedding model {model.name} cannot run: its files are missing from data/models "
                "or its provider is not supported"
            ),
            status_code=409,
        )

    task_id = str(uuid.uuid4())
    lock = TokenLock(await get_redis(), backfill_lock_key(model_id))
    try:
        acquired = await acquire_run_lock(lock, task_id, EMBED_BACKFILL_LOCK_TTL, _task_state)
    except LockUnavailableError as exc:
        raise AppError(
            code="lock_unavailable",
            message="Cannot start a backfill right now: the run lock is unavailable. Try again later.",
            status_code=503,
        ) from exc
    if not acquired:
        raise AppError(
            code="embedding_backfill_running",
            message=f"A backfill of embedding model {model.name} is already running.",
            status_code=409,
            details=await _backfill_status(db, model_id),
        )
    try:
        backfill_model_embeddings.apply_async(
            args=[model_id, reembed, restart], kwargs={"requested_by_id": current_user.id}, task_id=task_id
        )
    except Exception as exc:
        await lock.release(task_id)
        raise AppError(
            code="queue_unavailable",
            message="Cannot start a backfill right now: the task queue is unavailable.",
            status_code=503,
        ) from exc
    details = {"model_id": model_id, "model_name": model.name, "task_id": task_id, "reembed": reembed}
    await _audit.log_event(
        db,
        AuditEvent.EMBEDDING_BACKFILL_STARTED,
        user_id=current_user.id,
        resource_type="embedding_model",
        resource_id=model_id,
        details=details | {"restart": restart} | principal_details(current_user),
        request=request,
    )

    return {"status": "backfill_started", "model_id": model_id, "reembed": reembed, "task_id": task_id}


@router.get("/admin/embedding-models/{model_id}/backfill/status/")
async def backfill_model_status(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Whether a backfill of the model runs, and its progress (``job``: rows done of the total, times, state)."""
    await _model_or_404(db, model_id)
    return await _backfill_status(db, model_id)


async def _model_or_404(db: AsyncSession, model_id: int) -> EmbeddingModel:
    model = (await db.execute(select(EmbeddingModel).where(EmbeddingModel.id == model_id))).scalar_one_or_none()
    if model is None:
        raise NotFoundError(f"Embedding model {model_id} not found")
    return model


def _task_state(task_id: str) -> str:
    from celery.result import AsyncResult

    from specivo.tasks import celery_app

    return str(AsyncResult(task_id, app=celery_app).state)


async def _backfill_status(db: AsyncSession, model_id: int) -> dict:
    """The run lock's holder (the task running now, if any) and the job's durable progress."""
    from specivo.core.locks import FINISHED_TASK_STATES
    from specivo.services import maintenance_jobs
    from specivo.services.embedding_service import backfill_lock_key

    task_id: str | None = None
    lock_unavailable = False
    try:
        task_id = await TokenLock(await get_redis(), backfill_lock_key(model_id)).holder()
    except LockUnavailableError:
        lock_unavailable = True
    state = _task_state(task_id) if task_id else "IDLE"
    return {
        "task_id": task_id,
        "state": state,
        "running": bool(task_id) and state not in FINISHED_TASK_STATES,
        "lock_unavailable": lock_unavailable,
        "job": await maintenance_jobs.describe(
            db, maintenance_jobs.JOB_EMBEDDING_BACKFILL, maintenance_jobs.model_scope(model_id)
        ),
    }
