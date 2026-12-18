"""Helpers for tests that need a model's HNSW vector index to answer like an exact ranking.

Every embedding model has its own partition of ``chunk_embeddings`` and its own
HNSW index on it (``specivo.search.vectors``). A model a test registers gets
both inside the test's transaction (``tests/integration/vector_storage.py``), so
the graph holds only the rows that test wrote, never another worker's or a
rolled-back test's. The index is still approximate, and on a handful of rows
the planner prefers a sequential scan.

:func:`private_index_scans` rebuilds the model's index over the rows the test
sees (one bulk build is what the upgrade and a backfill produce too), refreshes
the statistics and turns sequential scans, bitmap scans and sorts off, so the
planner takes the index. Everything is transaction-local and rolled back with the test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.vector_partitions import ModelVectorTable
from specivo.models.search import EmbeddingModel
from specivo.search import vectors

#: Plans the planner takes over the HNSW index on a few rows: a scan of the table, or of its
#: primary key (``model_id`` is its second column) followed by a sort.
_OFF = ("enable_seqscan", "enable_bitmapscan", "enable_sort")


def index_name(model: EmbeddingModel, table: ModelVectorTable = vectors.CHUNKS) -> str:
    """The name of *model*'s HNSW index on its partition of *table* (``chunk_embeddings`` by default)."""
    return table.index(model.id)


async def rebuild_hnsw_index(db: AsyncSession, model: EmbeddingModel, table: ModelVectorTable = vectors.CHUNKS) -> None:
    """Recreate *model*'s HNSW index on *table* over the rows this transaction sees (and that only)."""
    name = index_name(model, table)
    await db.execute(text(f"DROP INDEX {name}"))
    await db.execute(text(table.index_sql(model.id, model.dimensions)))
    await db.execute(text(f"ANALYZE {table.partition(model.id)}"))


@asynccontextmanager
async def private_index_scans(
    db: AsyncSession, model: EmbeddingModel, table: ModelVectorTable = vectors.CHUNKS
) -> AsyncIterator[None]:
    """A clean index of *model* on *table*, which the planner takes even for the few rows a test holds."""
    await rebuild_hnsw_index(db, model, table)
    for setting in _OFF:
        await db.execute(text(f"SET LOCAL {setting} = off"))
    try:
        yield
    finally:
        for setting in _OFF:
            await db.execute(text(f"SET LOCAL {setting} = on"))
