"""Celery tasks for async embedding generation.

Tasks:
- embed_search_sources: Embed the chunks of the given sources that have no embedding yet.
  Queued after every commit that writes chunks (see ``search_index_service``).
- backfill_model_embeddings: Embed every chunk that has no embedding for a model, or re-embed them all.

Both run on the ``EMBEDDING_QUEUE`` queue (see ``specivo.tasks``), so only the
worker that consumes it loads the model.
"""

from __future__ import annotations

import logging

from celery.signals import worker_ready

from specivo.core.constants import CELERY_MAX_RETRIES, CELERY_RETRY_DELAY_EMBEDDING
from specivo.tasks import EMBEDDING_QUEUE, celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True, ignore_result=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=CELERY_RETRY_DELAY_EMBEDDING
)
def embed_search_sources(self, sources: list[list]) -> None:
    """Embed the chunks of *sources* that have no embedding for the default model.

    Idempotent: a source deleted or already embedded since the task was queued
    is skipped, so a duplicate or late task costs one query per source. Does
    nothing when no embedding model can run in this worker.

    Args:
        sources: ``[source_type, entity_id]`` pairs, with source_type one of the
            :class:`~specivo.schemas.search.SearchSourceType` values. Lists
            rather than tuples because Celery serializes task args to JSON.
    """
    from specivo.services.search_index_service import describe_error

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
    """Embed each source in its own transaction, so one failure loses only that source.

    Then the document vectors of the issues and wiki pages among them are
    brought in line with their chunks, and the suggested links of those whose
    vector changed are recomputed (``compute_similar_links``).
    """
    from specivo.services.embedding_service import EmbeddingService
    from specivo.services.search_index_service import describe_error

    service = EmbeddingService()

    async with task_session() as session:
        model = await service.get_default_model(session)
        if model is None or not service.is_model_usable(model):
            logger.debug("No usable embedding model; skipping %d search source(s)", len(sources))
            return
        model_id = model.id

        embedded: list[tuple[str, int]] = []
        for source_type, entity_id in sources:
            try:
                count = await service.embed_pending(session, [(source_type, entity_id)], model_id=model_id)
                await session.commit()
            except Exception as exc:  # one bad source must not block the rest
                await session.rollback()
                logger.warning("Embedding failed for %s %d: %s", source_type, entity_id, describe_error(exc))
                logger.debug("Embedding failure for %s %d", source_type, entity_id, exc_info=True)
                continue
            embedded.append((source_type, entity_id))
            if count:
                logger.info("Embedded %d chunk(s) for %s %d", count, source_type, entity_id)
        await _refresh_document_vectors(session, model_id, embedded)


async def _refresh_document_vectors(session, model_id: int, sources: list[tuple[str, int]]) -> None:
    """Update the vectors of the embedded issues and pages, and queue their suggested links when one changed.

    Suggestions are hints: a failure here is logged and left to the nightly sweep,
    never retried with the embedding task.
    """
    from specivo.models.link_suggestion import ITEM_TYPES
    from specivo.services.link_suggestion_service import dispatch_compute, refresh_vectors
    from specivo.services.search_index_service import describe_error

    items = [(t, i) for t, i in sources if t in ITEM_TYPES]
    if not items:
        return
    try:
        changed = await refresh_vectors(session, model_id, items=items)
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        logger.warning("Could not update the document vectors of %d item(s): %s", len(items), describe_error(exc))
        return
    if changed:
        dispatch_compute(items=changed)


def _consumes_embedding_queue(consumer: object) -> bool:
    """Whether the starting worker listens on the embedding queue (True when unknown)."""
    try:
        queues = consumer.task_consumer.queues  # type: ignore[attr-defined]
        return any(queue.name == EMBEDDING_QUEUE for queue in queues)
    except Exception:  # only decides whether to log a status line  # noqa: BLE001
        return True


@worker_ready.connect
def _log_embedding_model_status(sender: object = None, **_kwargs) -> None:
    """Say once, at start of the worker that embeds, whether semantic indexing can run there."""
    if sender is not None and not _consumes_embedding_queue(sender):
        return
    try:
        run_async(_log_model_status_async())
    except Exception as exc:  # a status line must not stop the worker  # noqa: BLE001
        from specivo.services.search_index_service import describe_error

        logger.info("Could not check the embedding model at worker start: %s", describe_error(exc))


async def _log_model_status_async() -> None:
    from specivo.services.embedding_service import EmbeddingService

    service = EmbeddingService()
    async with task_session() as session:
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
            "Semantic indexing is off: the files for embedding model %s are not in data/models; "
            "keyword search is unaffected",
            model.name,
        )


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def backfill_model_embeddings(self, model_id: int, reembed: bool = False) -> None:
    """Embed the chunks that have no embedding for a model, or all chunks with *reembed*.

    Args:
        model_id: ID of the EmbeddingModel to backfill.
        reembed: Recompute embeddings that already exist too.
    """
    from specivo.services.search_index_service import describe_error

    try:
        run_async(_backfill_async(model_id, reembed))
    except Exception as exc:
        # As in embed_search_sources: a database error's message quotes chunk content.
        reason = describe_error(exc)
        logger.warning("Failed to backfill model %d: %s", model_id, reason)
        logger.debug("Backfill failure for model %d", model_id, exc_info=True)
        raise self.retry(exc=RuntimeError(reason)) from None


async def _backfill_async(model_id: int, reembed: bool = False) -> None:
    """Async implementation of model backfill."""
    from specivo.models.search import EmbeddingModel
    from specivo.search import vectors
    from specivo.services.embedding_service import EmbeddingService

    embedding = EmbeddingService()

    # The model's partitions first, committed on their own: creating them stops
    # content writes until the transaction ends, so not for the whole backfill.
    async with task_session() as session:
        model = await session.get(EmbeddingModel, model_id)
        if model is not None and embedding.is_model_usable(model):
            await vectors.ensure_model_storage(session, model)
            await session.commit()

    async with task_session() as session:
        count = await embedding.backfill_model(session, model_id, reembed=reembed)
        await session.commit()
        if count:
            # The parents' statistics feed the join estimates; nothing else refreshes them.
            await vectors.analyze(session)
            await session.commit()
        logger.info("Backfill complete: %d embeddings for model %d", count, model_id)
        # Every vector may have moved: recompute the suggested links of each project now.
        from specivo.services.link_suggestion_service import dispatch_compute, projects_with_vectors_or_embeddings

        for project_id in await projects_with_vectors_or_embeddings(session, model_id):
            dispatch_compute(project_id=project_id)
