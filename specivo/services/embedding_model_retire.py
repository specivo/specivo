"""Retiring an embedding model: its vectors dropped without holding up search, then its row deleted.

An administrator's ``DELETE /admin/embedding-models/{id}/`` only records the
retire (:func:`start`, a ``maintenance_jobs`` row, job
``embedding_model_retire``, scope ``model:<id>``) and queues the
``retire_embedding_model`` task, answering 202. The task (:func:`run`):

1. takes the model's backfill advisory lock, so no backfill writes to the
   partitions meanwhile (a backfill holding it makes the task try later);
2. detaches each vector partition of the model concurrently and drops it
   (:func:`specivo.search.vectors.retire_model_storage_concurrently`): the
   parents are never locked against searches or writes. A lock that stays
   busy raises :class:`VectorStorageBusyError` and the task retries with a
   growing delay; an interrupted detach is finished by the next try;
3. deletes the model's row and marks the job done.

While the job is running, or failed, the model is "retiring": a backfill of
it is refused, and :func:`status` says how far it got. A failed retire is
started again by another ``DELETE``.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import try_advisory_lock
from specivo.models.maintenance_job import JOB_DONE
from specivo.models.search import EmbeddingModel
from specivo.search import vectors
from specivo.services import maintenance_jobs as jobs

logger = logging.getLogger(__name__)

JOB = jobs.JOB_MODEL_RETIRE
#: The steps of a retire, shown as its progress: one per vector table, then the model's row.
STEPS = len(vectors.PARTITIONED_TABLES) + 1


def refuse_default(model: EmbeddingModel) -> None:
    """Raise 409 for the default model: search and suggested links read it."""
    if model.is_default:
        raise AppError(
            code="embedding_model_is_default",
            message=f"Embedding model {model.name} is the default; make another model the default first",
            status_code=409,
        )


async def status(session: AsyncSession, model_id: int) -> dict[str, Any] | None:
    """The retire job of *model_id* as shown to an administrator, or None when none was asked."""
    return await jobs.describe(session, JOB, jobs.model_scope(model_id))


async def is_retiring(session: AsyncSession, model_id: int) -> bool:
    """Whether a retire of *model_id* was asked and has not finished (running, or failed)."""
    job = await status(session, model_id)
    return job is not None and job["state"] != JOB_DONE


async def retiring_ids(session: AsyncSession) -> set[int]:
    """The models whose retire was asked and has not finished."""
    return {
        int(job["scope"].removeprefix("model:"))
        for job in await jobs.list_jobs(session, JOB)
        if job["state"] != JOB_DONE and job["scope"].startswith("model:")
    }


async def start(session: AsyncSession, model: EmbeddingModel, task_id: str) -> None:
    """Record the retire of *model* as running under *task_id* (the default model is refused); the caller commits."""
    refuse_default(model)

    async def total() -> tuple[int, bool]:
        return STEPS, False

    await jobs.start(session, JOB, jobs.model_scope(model.id), restart=True, task_id=task_id, total=total)


async def run(engine: AsyncEngine, model_id: int, task_id: str | None) -> bool:
    """Retire *model_id* (see the module docstring); False when there was nothing left to do or it was refused.

    Raises :class:`VectorStorageBusyError` when a backfill of the model runs
    or a table lock stayed busy: the task tries again later, and the next try
    picks up where this one stopped.
    """
    run_ = jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id)
    async with try_advisory_lock(engine, int(LockNamespace.EMBEDDING_BACKFILL), model_id) as acquired:
        if not acquired:
            raise vectors.VectorStorageBusyError(f"a backfill of embedding model {model_id} is running")
        async with AsyncSession(engine, expire_on_commit=False) as session:
            model = await session.get(EmbeddingModel, model_id)
            if model is not None and model.is_default:
                # Made the default since the retire was asked: keep it, and say why on the job.
                await jobs.fail(session, run_, AppError("embedding_model_is_default", "the model is the default"))
                await session.commit()
                return False
        dropped = await vectors.retire_model_storage_concurrently(engine, model_id)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await jobs.advance(session, run_, {"dropped": dropped}, len(vectors.PARTITIONED_TABLES))
            deleted = await session.execute(
                delete(EmbeddingModel)
                .where(EmbeddingModel.id == model_id, EmbeddingModel.is_default.is_(False))
                .execution_options(synchronize_session=False)
            )
            await jobs.advance(session, run_, {"dropped": dropped, "row": "deleted"}, 1)
            await jobs.finish(session, run_)
            await session.commit()
    logger.info("Retired embedding model %d: dropped %s", model_id, ", ".join(dropped) or "no partitions")
    return bool(dropped) or bool(getattr(deleted, "rowcount", 0))


async def fail(engine: AsyncEngine, model_id: int, task_id: str | None, exc: BaseException) -> None:
    """Mark the retire of *model_id* failed by *exc* (its last try); another ``DELETE`` starts it again."""
    run_ = jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id)
    async with AsyncSession(engine) as session:
        await jobs.fail(session, run_, exc)
        await session.commit()


async def fail_request(session: AsyncSession, model_id: int, task_id: str, exc: BaseException) -> None:
    """Mark the retire just started under *task_id* failed (its task could not be queued); the caller commits."""
    await jobs.fail(session, jobs.JobRun(JOB, jobs.model_scope(model_id), total=STEPS, task_id=task_id), exc)
