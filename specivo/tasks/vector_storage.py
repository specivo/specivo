"""Celery tasks that maintain the vector tables (``chunk_embeddings``, ``entity_vectors``).

- retire_embedding_model: detach (concurrently) and drop a model's vector
  partitions, then delete its row. Queued by the admin API's ``DELETE``;
  retried with a growing delay while the tables are busy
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

#: Tries of a retire after the first, and the delay before the first retry (doubled each time, up to the
#: ceiling): about seven hours in all, long enough for a backfill of the model to finish.
RETIRE_MAX_RETRIES = 12
RETIRE_FIRST_RETRY_SECONDS = 30
RETIRE_MAX_RETRY_SECONDS = 3600


def retire_retry_delay(retries: int) -> int:
    """Seconds before the retry that follows *retries* earlier retries."""
    return int(min(RETIRE_FIRST_RETRY_SECONDS * 2**retries, RETIRE_MAX_RETRY_SECONDS))


@celery_app.task(bind=True, max_retries=RETIRE_MAX_RETRIES)
def retire_embedding_model(self, model_id: int) -> None:
    """Drop the vector partitions of *model_id* without blocking search, then delete the model.

    A busy table or a running backfill of the model is retried after
    :func:`retire_retry_delay`; so is any other failure (the database away).
    The last failure marks the job failed. Stops at once when a newer retire
    of the model took the job over.
    """
    from specivo.core.vector_partitions import VectorStorageError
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
        if retries >= int(self.max_retries or 0):
            logger.error("Retire of embedding model %d failed for good: %s", model_id, reason)
            run_async(_fail_async(model_id, self.request.id, exc))
            raise RuntimeError(reason) from None
        delay = retire_retry_delay(retries)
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
