"""An embedding model by id, and the state of its backfill run: what the lifecycle and the drop both read.

Kept apart from :mod:`specivo.services.embedding_model_lifecycle` (which
judges registrations, activations and backfills, and asks the drop module
whether a model is being dropped) and :mod:`specivo.services.embedding_model_drop`
(which refuses to drop a model while its backfill runs), so neither of the two
has to import the other inside a function.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.search import EmbeddingModel


async def get_model(session: AsyncSession, model_id: int, *, for_update: bool = False) -> EmbeddingModel:
    """The model *model_id*, or 404."""
    stmt = select(EmbeddingModel).where(EmbeddingModel.id == model_id)
    model = (await session.execute(stmt.with_for_update() if for_update else stmt)).scalar_one_or_none()
    if model is None:
        raise NotFoundError(f"Embedding model {model_id} not found")
    return model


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
