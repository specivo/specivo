"""Celery tasks for async embedding generation.

Tasks:
- embed_search_sources: Embed the chunks of the given sources that have no embedding yet, for
  every model being written. Queued after every commit that writes chunks (see ``search_index_service``).
- backfill_model_embeddings: Embed every chunk that has no embedding for a model; for a model being
  built, then build its vector indexes and document vectors
  (``embedding_model_lifecycle.finish_backfill``).

- embed_conversation_chunks: Embed new search chunks of meetings and chats, for every model being written.
- embed_missing_conversation_chunks: The same for every such chunk without an embedding; daily, and after
  the index backfill (``specivo.services.conversation_embeddings``).

All run on the ``EMBEDDING_QUEUE`` queue (see ``specivo.tasks``), so only the
worker that consumes it loads the model. Each process of that worker also
answers search query embeddings for the API, from threads of its own
(:mod:`specivo.services.query_embedding_server`), with the same model copy.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Coroutine
from typing import Any

from celery.signals import worker_init, worker_process_init, worker_process_shutdown, worker_ready

from specivo.core.constants import CELERY_MAX_RETRIES, CELERY_RETRY_DELAY_EMBEDDING
from specivo.tasks import EMBEDDING_QUEUE, celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True, ignore_result=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=CELERY_RETRY_DELAY_EMBEDDING
)
def embed_search_sources(self, sources: list[list]) -> None:
    """Embed the chunks of *sources* that have no embedding, for the default model and one being built.

    Idempotent: a source deleted or already embedded since the task was queued
    is skipped, so a duplicate or late task costs one query per source. Does
    nothing when no embedding model can run in this worker.

    Args:
        sources: ``[source_type, entity_id]`` pairs, with source_type one of the
            :class:`~specivo.schemas.search.SearchSourceType` values. Lists
            rather than tuples because Celery serializes task args to JSON.
    """
    from specivo.core.error_text import describe_error

    try:
        run_async(_embed_sources_async([(str(t), int(i)) for t, i in sources]))
    except Exception as exc:
        # The message of a database error quotes its parameters, i.e. content:
        # keep it out of the warning and of the retry Celery records.
        reason = describe_error(exc)
        logger.warning("Embedding task failed for %d search source(s): %s", len(sources), reason)
        logger.debug("Embedding task failure", exc_info=True)
        raise self.retry(exc=RuntimeError(reason)) from None


async def _embed_sources_async(sources: list[tuple[str, int]]) -> None:
    """Embed each source for every model being written, each source and model in its own transaction.

    The models are the default and the one being built to replace it, if any
    (``embedding_service.write_targets``): a model being built gets every new
    chunk while its backfill walks the old ones. One failure loses only that
    source for that model. Then each model's document vectors of the issues and
    wiki pages among them are brought in line with their chunks; the suggested
    links of those whose vector changed are recomputed for the default model
    only (``compute_similar_links``), since only it is searched.
    """
    from specivo.services.embedding_service import EmbeddingService

    service = EmbeddingService()

    async with task_session() as session:
        models = [(model.id, model.is_default) for model in await service.usable_targets(session)]
        if not models:
            logger.debug("No usable embedding model; skipping %d search source(s)", len(sources))
            return
        for model_id, is_default in models:
            embedded = await _embed_for_model(session, service, model_id, sources)
            await _refresh_document_vectors(session, model_id, embedded, suggest=is_default)


async def _embed_for_model(session, service, model_id: int, sources: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Embed each of *sources* for *model_id* in a transaction of its own; the sources that went through."""
    from specivo.core.error_text import describe_error

    embedded: list[tuple[str, int]] = []
    for source_type, entity_id in sources:
        try:
            count = await service.embed_pending(session, [(source_type, entity_id)], model_id=model_id)
            await session.commit()
        except Exception as exc:  # one bad source must not block the rest
            await session.rollback()
            logger.warning(
                "Embedding failed for %s %d (model %d): %s", source_type, entity_id, model_id, describe_error(exc)
            )
            logger.debug("Embedding failure for %s %d", source_type, entity_id, exc_info=True)
            continue
        embedded.append((source_type, entity_id))
        if count:
            logger.info("Embedded %d chunk(s) for %s %d (model %d)", count, source_type, entity_id, model_id)
    return embedded


async def _refresh_document_vectors(
    session, model_id: int, sources: list[tuple[str, int]], *, suggest: bool = True
) -> None:
    """Update the vectors of the embedded issues and pages, and with *suggest* queue their suggested links.

    Suggestions are hints: a failure here is logged and left to the nightly sweep,
    never retried with the embedding task.
    """
    from specivo.core.error_text import describe_error
    from specivo.models.link_suggestion import ITEM_TYPES
    from specivo.services.link_suggestion_service import dispatch_compute, refresh_vectors

    items = [(t, i) for t, i in sources if t in ITEM_TYPES]
    if not items:
        return
    try:
        changed = await refresh_vectors(session, model_id, items=items)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - vectors are refreshed again later; the indexing itself stands
        await session.rollback()
        logger.warning("Could not update the document vectors of %d item(s): %s", len(items), describe_error(exc))
        return
    if changed and suggest:
        dispatch_compute(items=changed)


@celery_app.task(
    bind=True, ignore_result=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=CELERY_RETRY_DELAY_EMBEDDING
)
def embed_conversation_chunks(self, kind: str, chunk_ids: list[str]) -> None:
    """Embed the search chunks *chunk_ids* of conversations of *kind* that have no embedding.

    A chunk replaced or deleted meanwhile (an edit, a redaction) is skipped.
    """
    _retried(self, _embed_conversation_chunks_async(kind, [uuid.UUID(one) for one in chunk_ids]))


async def _embed_conversation_chunks_async(kind: str, chunk_ids: list[uuid.UUID]) -> int:
    from specivo.services.conversation_embeddings import embed_chunks

    async with task_session() as session:
        return await embed_chunks(session, kind, chunk_ids)


@celery_app.task(bind=True, ignore_result=True, max_retries=1, default_retry_delay=300)
def embed_missing_conversation_chunks(self) -> None:
    """Embed every search chunk of a conversation that should have an embedding and has none."""
    _retried(self, _embed_missing_conversation_chunks_async())


async def _embed_missing_conversation_chunks_async() -> int:
    from specivo.core.locks import beat_lock
    from specivo.services.conversation_embeddings import embed_missing

    async with beat_lock("specivo:embed_missing_conversation_chunks", 3600) as acquired:
        if not acquired:
            return 0
        async with task_session() as session:
            return await embed_missing(session)


def _retried(task, work: Coroutine[Any, Any, int]) -> None:
    """Run *work*; a failure is logged without its content (a database error quotes the text) and retried."""
    from specivo.core.error_text import describe_error

    failure = None
    try:
        run_async(work)
    except Exception as exc:  # noqa: BLE001 - logged without its content, then retried
        failure = describe_error(exc)
        logger.warning("Embedding of conversation chunks failed: %s", failure)
    if failure is not None:  # outside the except block: the error itself, which can quote the text, is not chained
        raise task.retry(exc=RuntimeError(failure))


def _consumes_embedding_queue(consumer: object) -> bool:
    """Whether the starting worker listens on the embedding queue (True when unknown)."""
    try:
        queues = consumer.task_consumer.queues  # type: ignore[attr-defined]
        return any(queue.name == EMBEDDING_QUEUE for queue in queues)
    except AttributeError, TypeError:  # not a consumer we know: only decides whether to log a status line
        return True


@worker_ready.connect
def _log_embedding_model_status(sender: object = None, **_kwargs) -> None:
    """Say once, at start of the worker that embeds, whether semantic indexing can run there."""
    if sender is not None and not _consumes_embedding_queue(sender):
        return
    try:
        run_async(_log_model_status_async())
    except Exception as exc:  # noqa: BLE001 - a status line must not stop the worker
        from specivo.core.error_text import describe_error

        logger.info("Could not check the embedding model at worker start: %s", describe_error(exc))


async def _log_model_status_async() -> None:
    """Store the fingerprints rows from before fingerprints lack (this worker holds the files), then say the status."""
    from specivo.services.embedding_model_lifecycle import fill_missing_fingerprints
    from specivo.services.embedding_service import EmbeddingService

    service = EmbeddingService()
    async with task_session() as session:
        await fill_missing_fingerprints(session)
        model = await service.get_default_model(session)
    if model is None:
        logger.info("Semantic indexing is off: no default embedding model is registered")
    elif service.is_model_usable(model):
        logger.info("Semantic indexing is on: embedding with %s", model.name)
    elif model.provider != "local":
        logger.warning(
            "Semantic indexing is off: embedding model %s uses provider %r, which is not supported "
            "(only the bundled local model is); keyword search is unaffected",
            model.name,
            model.provider,
        )
    else:
        logger.info(
            "Semantic indexing is off: the files for embedding model %s are missing from data/models or changed; "
            "keyword search is unaffected",
            model.name,
        )


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def backfill_model_embeddings(self, model_id: int, restart: bool = False, requested_by_id: int | None = None) -> None:
    """Embed the chunks that have no embedding for a model; for a model being built, then build its indexes.

    Dispatched by the admin API after it took the model's Redis run lock
    under this task's id (``backfill_lock_key``). Resumes an unfinished run
    unless *restart* (``EmbeddingService.backfill_model``).

    A failed attempt that will be retried keeps the run lock, so no other
    backfill of the model starts in between; the retry (same task id) resumes
    only if the job is still the one this task left failed.

    Args:
        model_id: ID of the EmbeddingModel to backfill.
        restart: Start from the first chunk instead of resuming.
        requested_by_id: The account that asked for the backfill, recorded on the job row.
    """
    from specivo.core.error_text import describe_error

    retries = int(self.request.retries or 0)
    try:
        run_async(
            _backfill_async(
                self.request.id,
                model_id,
                restart,
                requested_by_id=requested_by_id,
                retrying=retries > 0,
                keep_lock_on_error=retries < int(self.max_retries or 0),
            )
        )
    except Exception as exc:
        # As in embed_search_sources: a database error's message quotes chunk content.
        reason = describe_error(exc)
        logger.warning("Failed to backfill model %d: %s", model_id, reason)
        logger.debug("Backfill failure for model %d", model_id, exc_info=True)
        raise self.retry(args=[model_id, False], exc=RuntimeError(reason)) from None


async def _backfill_async(
    task_id: str | None,
    model_id: int,
    restart: bool = False,
    *,
    requested_by_id: int | None = None,
    retrying: bool = False,
    keep_lock_on_error: bool = False,
) -> None:
    """Run the backfill under the model's advisory lock, refreshing and finally releasing its Redis run lock.

    A second message for the same model (a redelivery, or a run started from
    the command line) finds the advisory lock held and does nothing. With
    *keep_lock_on_error* a failure leaves the Redis run lock held for the
    retry; a *retrying* run does nothing unless the job is still the one this
    task left failed and the run lock is still its own.
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings
    from specivo.core.lock_namespaces import LockNamespace
    from specivo.core.locks import LockLostError, TokenLock, try_advisory_lock
    from specivo.core.redis import get_redis
    from specivo.services.embedding_service import backfill_lock_key

    lock = TokenLock(await get_redis(), backfill_lock_key(model_id))
    token = task_id or ""
    if retrying and not await _retry_still_due(lock, token, model_id):
        logger.info("Embedding backfill of model %d moved on since this task failed; not retrying", model_id)
        return
    # Errors from this engine reach logs and job rows: keep row content out of their messages.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with try_advisory_lock(engine, int(LockNamespace.EMBEDDING_BACKFILL), model_id) as acquired:
            if not acquired:
                logger.info("Embedding backfill of model %d already running; nothing to do", model_id)
                return
            keep = False
            try:
                await _backfill_locked(engine, model_id, restart, task_id, lock, requested_by_id)
            except LockLostError:
                raise
            except Exception, asyncio.CancelledError:  # cancelled: stopped at the soft time limit
                keep = keep_lock_on_error
                raise
            finally:
                if keep:
                    await _keep_for_retry(lock, token)
                else:
                    await lock.release(token)
    finally:
        await engine.dispose()


async def _retry_still_due(lock, token: str, model_id: int) -> bool:
    """Whether a retry should resume: the run lock is still (or again) this task's, and the job is its failed run."""
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL

    holder = await lock.holder()
    if holder not in (None, token) or (holder is None and not await lock.acquire(token, EMBED_BACKFILL_LOCK_TTL)):
        return False
    if await _failed_by(model_id, token):
        return True
    await lock.release(token)
    return False


async def _failed_by(model_id: int, token: str) -> bool:
    from specivo.services import maintenance_jobs as jobs

    async with task_session() as session:
        row = await jobs.describe(session, jobs.JOB_EMBEDDING_BACKFILL, jobs.model_scope(model_id))
    return row is not None and row["state"] == "failed" and row["task_id"] == token


async def _keep_for_retry(lock, token: str) -> None:
    """Hold the run lock through the retry delay; it expires on its own if no retry comes."""
    from specivo.core.locks import LockUnavailableError
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL

    try:
        await lock.hold(token, EMBED_BACKFILL_LOCK_TTL)
    except LockUnavailableError:
        logger.warning("Could not reach Redis to keep %s for the retry", lock.key)


async def _backfill_locked(
    engine, model_id: int, restart: bool, task_id: str | None, lock, requested_by_id: int | None = None
) -> None:
    from specivo.core.locks import LockLostError, LockUnavailableError
    from specivo.services import embedding_model_lifecycle as lifecycle
    from specivo.services.embedding_service import EMBED_BACKFILL_LOCK_TTL, EmbeddingService

    token = task_id or ""  # the run lock's token, as the caller took it

    async def heartbeat(_run) -> None:
        try:
            held = await lock.hold(token, EMBED_BACKFILL_LOCK_TTL)
        except LockUnavailableError:
            logger.warning("Could not reach Redis to hold %s; carrying on", lock.key)
            held = True
        if not held:
            # Every batch is committed with its cursor, so stopping here loses nothing.
            raise LockLostError(f"The run lock {lock.key} was taken over")

    async with task_session() as session:
        if not await lifecycle.prepare_backfill(session, model_id):
            return
        count = await EmbeddingService().backfill_model(
            session,
            model_id,
            restart=restart,
            task_id=task_id,
            progress=heartbeat,
            requested_by_id=requested_by_id,
        )
        logger.info("Backfill complete: %d embeddings for model %d", count, model_id)
        await lifecycle.finish_backfill(engine, session, model_id, count)


# ---------------------------------------------------------------------------
# Query embedding server (specivo.services.query_embedding_relay)
# ---------------------------------------------------------------------------

#: Set in the worker's main process; the pool's processes inherit it (prefork) or are
#: that process (solo). ``eager``: the worker reads only the embedding queue and loads
#: the model before it serves; ``lazy``: it reads other queues too, and a process loads
#: the model on its first query; None: it does not serve.
_query_serve_mode: str | None = None
_query_server = None
#: Pools whose processes get ``worker_process_init``, where the server starts.
_SERVING_POOLS = ("prefork", "solo")


def _worker_queue_names(worker: object) -> set[str] | None:
    """Names of the queues a starting worker consumes, or None when unknown."""
    try:
        return set(worker.app.amqp.queues.consume_from)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - only decides whether to serve queries
        return None


def _pool_name(worker: object) -> str:
    pool = getattr(worker, "pool_cls", None)
    if pool is None:
        return "prefork"  # Celery's default
    return pool if isinstance(pool, str) else f"{getattr(pool, '__module__', '')}.{getattr(pool, '__name__', '')}"


@worker_init.connect
def _note_query_embedding_role(sender: object = None, **_kwargs) -> None:
    """Whether and how this worker answers query embeddings: the one that consumes the embedding queue does."""
    global _query_serve_mode
    names = _worker_queue_names(sender)
    if names is None or EMBEDDING_QUEUE not in names:
        _query_serve_mode = None
        return
    _query_serve_mode = "eager" if names == {EMBEDDING_QUEUE} else "lazy"
    pool = _pool_name(sender)
    if not any(name in pool for name in _SERVING_POOLS):
        logger.warning(
            "This worker reads the embedding queue with the %s pool, which does not answer search query "
            "embeddings (only prefork and solo do); hybrid search falls back to keyword matching",
            pool,
        )


@worker_process_init.connect
def _start_query_embedding_server(**_kwargs) -> None:
    """In each process of the embedding worker, start the threads that answer query embeddings."""
    global _query_server
    if _query_serve_mode is None or _query_server is not None:
        return
    from functools import partial

    from specivo.core.config import get_settings
    from specivo.services.embedding_service import EmbeddingService
    from specivo.services.query_embedding_server import ModelDirectory, QueryEmbeddingServer, ServerOptions

    warm_up = partial(_warm_up_default_model, load=_query_serve_mode == "eager")
    _query_server = QueryEmbeddingServer(
        get_settings().redis_url, EmbeddingService().embed_sync, ModelDirectory().get, ServerOptions(warm_up=warm_up)
    )
    _query_server.start()


@worker_process_shutdown.connect
def _stop_query_embedding_server(**_kwargs) -> None:
    global _query_server
    if _query_server is not None:
        _query_server.stop(timeout=1.0)
        _query_server = None


def _warm_up_default_model(*, load: bool) -> bool:
    """Whether the default model can run in this process; with *load*, load it too (runs in a server thread)."""
    from specivo.services.embedding_service import EmbeddingService
    from specivo.services.query_embedding_server import run_with_session

    service = EmbeddingService()
    model = run_with_session(service.get_default_model)
    if model is None or model.provider != "local" or not service.is_model_usable(model):
        return False
    if load:
        service.embed_sync("warm-up", model, intent="query")
    return True
