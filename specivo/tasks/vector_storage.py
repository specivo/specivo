"""Celery tasks that maintain the vector tables (``chunk_embeddings``, ``entity_vectors``).

- retire_embedding_model: detach (concurrently) and drop a model's vector
  partitions, then delete its row. Queued by the admin API's ``DELETE``;
  retried with a growing delay while the tables are busy, acknowledged late
  so a worker's death gives it back to the queue
  (``specivo.services.embedding_model_retire``).
- analyze_vector_tables: refresh the planner statistics of the partitioned
  parents, daily (beat). Autovacuum analyzes the partitions but never a
  partitioned parent, and the join estimates of every vector query read the
  parent's statistics.

Both run on the default queue: neither loads the embedding model.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine

from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


@celery_app.task(bind=True, max_retries=None, acks_late=True, reject_on_worker_lost=True)
def retire_embedding_model(self, model_id: int) -> None:
    """Drop the vector partitions of *model_id* without blocking search, then delete the model.

    A busy table or a running backfill of the model is retried after
    ``embedding_model_retire.retry_delay``; so is any other failure (the
    database away), up to ``embedding_model_retire.MAX_RETRIES`` times. The
    last failure marks the job failed. Stops at once when a newer retire of the
    model took the job over.

    Acknowledged only once it ends, and given back to the queue when its
    worker dies: a retire lost with its worker would leave the job running
    and the model's backfills refused. Running it twice is harmless: every
    step checks what is left to do.
    """
    from specivo.core.vector_partitions import VectorStorageError
    from specivo.services import embedding_model_retire
    from specivo.services.maintenance_jobs import JobTakenOverError
    from specivo.services.search_index_service import describe_error

    retries = int(self.request.retries or 0)
    try:
        run_async(_retire_async(model_id, self.request.id))
    except JobTakenOverError:
        logger.info("Retire of embedding model %d was taken over by a newer request", model_id)
    except Exception as exc:  # every failure is retried, then recorded on the job  # noqa: BLE001
        # Our own messages name tables only; a database error's message may quote row content.
        reason = str(exc) if isinstance(exc, VectorStorageError) else describe_error(exc)
        if retries >= embedding_model_retire.MAX_RETRIES:
            logger.error("Retire of embedding model %d failed for good: %s", model_id, reason)
            run_async(_fail_async(model_id, self.request.id, exc))
            raise RuntimeError(reason) from None
        delay = embedding_model_retire.retry_delay(retries)
        logger.warning("Retire of embedding model %d: %s; trying again in %d s", model_id, reason, delay)
        raise self.retry(countdown=delay, exc=RuntimeError(reason)) from None


async def _retire_async(model_id: int, task_id: str | None) -> None:
    from specivo.services import embedding_model_retire

    async with _engine() as engine:
        await embedding_model_retire.run(engine, model_id, task_id)


async def _fail_async(model_id: int, task_id: str | None, exc: BaseException) -> None:
    from specivo.services import embedding_model_retire

    async with _engine() as engine:
        await embedding_model_retire.fail(engine, model_id, task_id, exc)


@asynccontextmanager
async def _engine() -> AsyncIterator[AsyncEngine]:
    """A NullPool engine for this task's loop, disposed after (see ``specivo.tasks._async``)."""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings

    # Errors reach logs and the job row: keep statement parameters out of their messages.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@celery_app.task(ignore_result=True)
def analyze_vector_tables() -> None:
    """Refresh the planner statistics of the vector tables' partitioned parents (daily, beat)."""
    run_async(_analyze_async())


async def _analyze_async() -> None:
    from specivo.search import vectors

    async with task_session() as session:
        analyzed = await vectors.analyze(session)
        await session.commit()
    logger.info("Analyzed %s", ", ".join(analyzed))
