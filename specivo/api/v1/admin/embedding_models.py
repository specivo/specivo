"""Admin API for embedding model management.

Only the bundled local model, registered by the seed command, can run, so the
API cannot register models: it lists them, deletes one and starts a backfill.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.locks import LockUnavailableError, TokenLock, acquire_run_lock
from specivo.core.redis import get_redis
from specivo.models.search import EmbeddingModel
from specivo.models.user import User

router = APIRouter(tags=["admin"])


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

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/admin/embedding-models/", response_model=list[EmbeddingModelOut])
async def list_embedding_models(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[EmbeddingModel]:
    """List all registered embedding models (admin only)."""
    result = await db.execute(select(EmbeddingModel).order_by(EmbeddingModel.id))
    return list(result.scalars().all())


@router.delete("/admin/embedding-models/{model_id}/", status_code=204)
async def delete_embedding_model(
    model_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete an embedding model and its vectors (admin only); the default model is refused (409)."""
    from specivo.services.embedding_service import EmbeddingService

    result = await db.execute(select(EmbeddingModel).where(EmbeddingModel.id == model_id))
    model = result.scalar_one_or_none()
    if model is None:
        raise NotFoundError(f"Embedding model {model_id} not found")
    await EmbeddingService().delete_model(db, model)
    return Response(status_code=204)


@router.post("/admin/embedding-models/{model_id}/backfill/", status_code=202)
async def backfill_model(
    model_id: int,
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
    when a backfill of the model is already running.
    """
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL, EmbeddingService, backfill_lock_key
    from specivo.tasks.embeddings import backfill_model_embeddings

    model = await _model_or_404(db, model_id)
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
        backfill_model_embeddings.apply_async(args=[model_id, reembed, restart], task_id=task_id)
    except Exception as exc:
        await lock.release(task_id)
        raise AppError(
            code="queue_unavailable",
            message="Cannot start a backfill right now: the task queue is unavailable.",
            status_code=503,
        ) from exc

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
