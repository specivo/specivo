"""The embeddings of conversation chunks: queueing, reading what is missing, storing, and one index per model.

This package never runs a model. Core does (the port ``EmbeddingModels``): it
is told of new chunks (:func:`queue`), reads the texts that lack a vector
(:func:`lacking`), and stores what the model made of them (:func:`store`),
which keeps only vectors of chunks that are still there.

``CONVERSATION_EMBEDDINGS`` says which chunks get a vector: those of the last
12 months (``recent``, by the time they were said), ``all`` or none
(``off``). Vectors stored before a chunk grew older than that stay.

Every model has one HNSW index, partial on its ``model_id``, on the
partitioned table itself (:func:`ensure_index`): PostgreSQL then keeps one on
each leaf, also on a month that is attached later. It is made before the first
vector of the model is stored, and dropped with the model's vectors
(:func:`forget_model`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, exists, func, select, text, true, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import SCHEMA
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from specivo.core import vector_partitions
from specivo.core.config import get_settings
from specivo.core.sql_ids import values_in

TABLE = f"{SCHEMA}.passage_embeddings"
#: How old a chunk may be to get a vector with ``CONVERSATION_EMBEDDINGS=recent``: the default window of a search.
RECENT = timedelta(days=366)

#: ``(kind, chunk id)``: the key of a chunk, and the cursor of a walk over all of them.
ChunkKey = tuple[str, uuid.UUID]


def _since() -> datetime | None:
    """The oldest time a chunk that gets a vector was said; None for no limit."""
    return datetime.now(UTC) - RECENT if get_settings().conversation_embeddings == "recent" else None


def _wanted() -> ColumnElement[bool]:
    since = _since()
    return true() if since is None else PassageChunk.occurred_to >= since


def enabled() -> bool:
    """Whether conversations are embedded at all."""
    return get_settings().conversation_embeddings != "off"


def queue(session: AsyncSession, kind: str, chunks: Collection[tuple[uuid.UUID, datetime]]) -> None:
    """Have the new *chunks* (id, time of the last word) embedded once the transaction commits."""
    since = _since()
    ids = [chunk_id for chunk_id, at in chunks if since is None or at >= since]
    if ids and enabled():
        ports.embedding_models().queue(session, kind, ids)


def _lacks(model_id: int) -> ColumnElement[bool]:
    return ~exists(
        select(PassageEmbedding.chunk_id).where(
            PassageEmbedding.kind == PassageChunk.kind,
            PassageEmbedding.chunk_id == PassageChunk.id,
            PassageEmbedding.model_id == model_id,
        )
    )


async def lacking(
    session: AsyncSession, model_id: int, kind: str, ids: Collection[uuid.UUID]
) -> list[tuple[ChunkKey, str]]:
    """The chunks among *ids* that are still there and have no vector of the model, with their text."""
    if not enabled():
        return []
    rows = await session.execute(
        select(PassageChunk.id, PassageChunk.content)
        .where(PassageChunk.kind == kind, values_in(PassageChunk.id, ids), _wanted(), _lacks(model_id))
        .order_by(PassageChunk.id)
    )
    return [((kind, chunk_id), content) for chunk_id, content in rows]


async def lacking_after(
    session: AsyncSession, model_id: int, after: ChunkKey | None, limit: int
) -> list[tuple[ChunkKey, str]]:
    """The next *limit* chunks after *after* that should have a vector of the model and do not, with their text."""
    if not enabled():
        return []
    stmt = select(PassageChunk.kind, PassageChunk.id, PassageChunk.content).where(_wanted(), _lacks(model_id))
    if after is not None:
        stmt = stmt.where(tuple_(PassageChunk.kind, PassageChunk.id) > tuple_(*after))
    rows = await session.execute(stmt.order_by(PassageChunk.kind, PassageChunk.id).limit(limit))
    return [((kind, chunk_id), content) for kind, chunk_id, content in rows]


async def count_lacking(session: AsyncSession, model_id: int, *, waiting: timedelta | None = None) -> int:
    """How many chunks should have a vector of the model and do not; with *waiting*, only those cut longer ago."""
    if not enabled():
        return 0
    stmt = select(func.count(PassageChunk.id)).where(_wanted(), _lacks(model_id))
    if waiting is not None:
        stmt = stmt.where(PassageChunk.created_at < func.now() - waiting)
    return int(await session.scalar(stmt) or 0)


async def store(session: AsyncSession, model_id: int, rows: Sequence[tuple[ChunkKey, Sequence[float]]]) -> int:
    """Store the vectors of the chunks that are still there; how many. The caller commits.

    The chunks are held until then (``FOR KEY SHARE``, in key order): a
    redaction that deletes one waits, and its cascade then sees the vector.
    """
    if not rows:
        return 0
    vectors = {key: list(vector) for key, vector in rows}
    held: list[tuple[ChunkKey, int]] = []
    for kind in sorted({key[0] for key in vectors}):
        found = await session.execute(
            select(PassageChunk.id, PassageChunk.project_id)
            .where(PassageChunk.kind == kind, values_in(PassageChunk.id, [key[1] for key in vectors if key[0] == kind]))
            .order_by(PassageChunk.id)
            .with_for_update(read=True, key_share=True)
        )
        held += [((kind, chunk_id), project_id) for chunk_id, project_id in found]
    if held:
        values: list[dict[str, Any]] = [
            {
                "kind": key[0],
                "chunk_id": key[1],
                "model_id": model_id,
                "project_id": project_id,
                "embedding": vectors[key],
            }
            for key, project_id in held
        ]
        await session.execute(insert(PassageEmbedding).on_conflict_do_nothing(), values)
    return len(held)


def index_name(model_id: int) -> str:
    return f"ix_passage_embeddings_m{int(model_id)}_hnsw"


async def ensure_index(session: AsyncSession, model_id: int, dimensions: int) -> bool:
    """Make the model's index where it is missing; True when it was. The caller commits, before it stores vectors."""
    return await vector_partitions.ensure_shared_index(
        session, vector_partitions.SharedIndex(TABLE, index_name(model_id), "embedding", model_id, dimensions)
    )


async def forget_model(session: AsyncSession, model_id: int) -> bool:
    """Drop the model's index and delete its vectors, partition by partition, each committed; whether there were any."""
    found = await vector_partitions.drop_shared_index(session, TABLE, index_name(model_id))
    await session.commit()
    leaves = await session.scalars(
        text("SELECT CAST(relid AS text) FROM pg_partition_tree(to_regclass(:table)) WHERE isleaf ORDER BY 1"),
        {"table": TABLE},
    )
    for leaf in leaves.all():
        # The name comes from the catalog, quoted by regclass where it has to be.
        result = await session.execute(text(f"DELETE FROM {leaf} WHERE model_id = :model"), {"model": model_id})  # noqa: S608
        found |= bool(getattr(result, "rowcount", 0))
        await session.commit()
    return found


async def analyze(session: AsyncSession) -> list[str]:
    """Refresh the planner statistics of both search tables, which autovacuum never does for a partitioned parent."""
    tables = [f"{SCHEMA}.passage_chunks", TABLE]
    for table in tables:
        await session.execute(text(f"ANALYZE {table}"))
    return tables
