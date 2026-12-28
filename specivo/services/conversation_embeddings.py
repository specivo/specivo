"""Embedding the search chunks of meetings and chats: queued after a commit, or caught up by a walk.

The chunks and their vectors are the conversations package's (``conv``, never
joined with core); the models are core's. New chunks are queued by the
package's index through the port ``EmbeddingModels`` (:class:`CoreEmbeddingModels`)
and embedded by the ``embed_conversation_chunks`` task for every model being
written (``embedding_service.write_targets``). :func:`backfill` embeds what
has no vector yet: after an upgrade, for a model being built, and for a task
that was lost. Where no model can run nothing is embedded, and full-text
search covers everything.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.task_limits import raise_if_soft_limit_reached
from specivo.models.search import EmbeddingModel
from specivo.services import embedding_model_drop
from specivo.services.embedding_service import EMBED_BACKFILL_BATCH, EmbeddingService, EmbeddingUnavailableError

logger = logging.getLogger(__name__)

#: Chunks per queued task: an import of a long meeting becomes several.
CHUNKS_PER_TASK = 500
#: Seconds a task waits: messages that follow each other replace the last chunk, and only the last one is embedded.
QUEUE_DELAY_SECONDS = 10
#: How long a new chunk may lack its embedding before a model being built counts as incomplete.
EXPECTED_WITHIN = timedelta(minutes=10)

_service = EmbeddingService()


def _queue_tasks(items: list[tuple[str, uuid.UUID]]) -> None:
    from specivo.tasks.embeddings import embed_conversation_chunks

    for kind in dict.fromkeys(kind for kind, _chunk_id in items):
        ids = [str(chunk_id) for found, chunk_id in items if found == kind]
        for begin in range(0, len(ids), CHUNKS_PER_TASK):
            # With the broker down this fails and is logged; the daily walk embeds them then.
            embed_conversation_chunks.apply_async(
                args=[kind, ids[begin : begin + CHUNKS_PER_TASK]], countdown=QUEUE_DELAY_SECONDS, retry=False
            )


_queue: AfterCommitQueue[tuple[str, uuid.UUID]] = AfterCommitQueue("specivo.conversation_embeddings", _queue_tasks)


class CoreEmbeddingModels:
    """The port ``EmbeddingModels``."""

    def queue(self, session: AsyncSession, kind: str, chunk_ids: Sequence[uuid.UUID]) -> None:
        _queue.extend(session, [(kind, chunk_id) for chunk_id in chunk_ids])


class ModelGoneError(EmbeddingUnavailableError):
    """The model was dropped, or its drop was asked, while it was embedding: its vectors are not stored."""


async def _hold(session: AsyncSession, model: EmbeddingModel) -> None:
    """Keep *model* from being dropped until the transaction ends (a drop locks the row before it starts)."""
    held = select(EmbeddingModel.id).where(EmbeddingModel.id == model.id).with_for_update(read=True, key_share=True)
    if await session.scalar(held) is None or await embedding_model_drop.is_dropping(session, model.id):
        await session.commit()  # lets the row go; a rollback would expire the models the caller still walks
        raise ModelGoneError(f"Embedding model {model.name} is being dropped")


async def _embed(
    session: AsyncSession, model: EmbeddingModel, rows: Sequence[tuple[conversations.ChunkKey, str]]
) -> int:
    """Embed the texts with no transaction open and store their vectors, committed; how many were stored."""
    await session.commit()
    found = await _service.generate_embeddings([content for _key, content in rows], model)
    vectors = [
        (key, vector)
        for (key, _content), vector in zip(rows, found or [None] * len(rows), strict=True)
        if vector is not None and len(vector) == model.dimensions
    ]
    if not vectors:
        raise EmbeddingUnavailableError(f"Embedding model {model.name} produced no vectors for conversations")
    await _hold(session, model)
    if await conversations.ensure_vector_index(session, model.id, model.dimensions):
        await session.commit()
        await _hold(session, model)
    stored = await conversations.store_embeddings(session, model.id, vectors)
    await session.commit()
    return stored


async def embed_chunks(session: AsyncSession, kind: str, chunk_ids: Sequence[uuid.UUID]) -> int:
    """Embed those of the chunks that are still there and have no vector, for each model being written. Commits."""
    count = 0
    for model in await _service.usable_targets(session):
        rows = await conversations.chunks_to_embed(session, model.id, kind, chunk_ids)
        if rows:
            with suppress(ModelGoneError):
                count += await _embed(session, model, rows)
    return count


async def backfill(
    session: AsyncSession,
    model: EmbeddingModel,
    *,
    batch_size: int = EMBED_BACKFILL_BATCH,
    after_batch: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Embed every chunk that should have a vector of *model* and has none, each batch committed; how many.

    A run that stops loses nothing: the next one finds what is still missing.
    """
    count, after = 0, None
    while True:
        raise_if_soft_limit_reached()
        rows = await conversations.next_chunks_to_embed(session, model.id, after, batch_size)
        if not rows:
            await session.commit()
            return count
        count += await _embed(session, model, rows)
        after = rows[-1][0]
        if after_batch is not None:
            await after_batch()


async def embed_missing(session: AsyncSession) -> int:
    """:func:`backfill` for every model being written that can run here."""
    count = 0
    for model in await _service.usable_targets(session):
        with suppress(ModelGoneError):
            count += await backfill(session, model)
    if count:
        logger.info("Embedded %d conversation chunks that had no vector", count)
    return count
