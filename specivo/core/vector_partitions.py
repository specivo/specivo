"""One list partition and one HNSW index per embedding model, for any table of ``halfvec`` vectors.

A table that stores vectors of several embedding models is ``PARTITION BY LIST
(model_id)``: each model gets its own partition, and each partition its own
HNSW index on ``(<column>::halfvec(<dimensions>)) halfvec_cosine_ops``. The
column is an untyped ``halfvec``; the cast in the index fixes the size, so a
model of any size up to :data:`MAX_INDEXED_DIMENSIONS` is indexed and two
models never share a graph. Retiring a model drops its partition, never a
row-by-row delete.

:class:`ModelVectorTable` names a table's partitions and indexes; the
functions here create and drop them:

- :func:`ensure_partition` creates the partition of a model (standalone, then
  ``ATTACH PARTITION``, which takes ``SHARE UPDATE EXCLUSIVE`` on the parent
  rather than the ``ACCESS EXCLUSIVE`` of ``CREATE TABLE ... PARTITION OF``) and
  its index. Idempotent, and safe when two calls for one model run at once:
  both take a transaction-level advisory lock per table and model first, and
  the second finds the work done.
- :func:`drop_partition` detaches and drops it.
- Both lock the tables the foreign keys point at first, in the application's
  write order (:attr:`ModelVectorTable.locks_first`), so they wait once and
  cannot deadlock with a writer. Those locks stop content writes until the
  caller's transaction ends: keep it short. Each waits at most
  :data:`LOCK_TIMEOUT` and then raises :class:`VectorStorageBusyError`.
- :func:`hnsw_index_sql` is the ``CREATE INDEX`` statement alone, with an
  optional predicate, for tables whose models share a partition (one partial
  index per model, ``WHERE model_id = N``).

The partition engine of :mod:`specivo.core.partitioning` is not used: it
manages month ranges (a default partition to split, months created ahead and
dropped by age), none of which a list partition per model has.

Names come from constants and integer ids, never from input; :func:`_checked`
refuses anything else before it is put into SQL.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace

logger = logging.getLogger(__name__)

#: The largest ``halfvec`` pgvector indexes with HNSW.
MAX_INDEXED_DIMENSIONS = 4000
#: The first key of the advisory locks taken while a partition is created or dropped.
ADVISORY_NAMESPACE = int(LockNamespace.VECTOR_PARTITIONS)
#: How long creating or dropping a partition waits for each table lock. While it waits, content
#: writes (and, for a drop, searches) queue behind it, so it gives up rather than stall them.
LOCK_TIMEOUT = "10s"
#: ``maintenance_work_mem`` for building an index over rows already loaded (transaction-local). The
#: build runs without parallel workers: their shared memory segment is this large, and a Docker
#: container's default 64 MB ``/dev/shm`` cannot hold it.
INDEX_BUILD_MEMORY = "256MB"

_NAME = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")


class VectorStorageError(RuntimeError):
    """A model's vectors cannot be stored with an index (its size is outside what pgvector indexes)."""


class VectorStorageBusyError(VectorStorageError):
    """A lock the change needs was held longer than :data:`LOCK_TIMEOUT`; nothing changed, try again."""


def _checked(value: str) -> str:
    if not _NAME.match(value):
        raise ValueError(f"refusing a table or index name that is not plain: {value!r}")
    return value


def _schema_and_name(table: str) -> tuple[str | None, str]:
    schema, _sep, name = table.rpartition(".")
    return (schema or None), name


def check_dimensions(dimensions: int) -> int:
    """*dimensions* when pgvector can index vectors of that size; :class:`VectorStorageError` otherwise."""
    if not isinstance(dimensions, int) or isinstance(dimensions, bool) or not 1 <= dimensions <= MAX_INDEXED_DIMENSIONS:
        raise VectorStorageError(
            f"an embedding model of {dimensions!r} dimensions cannot be indexed: "
            f"pgvector indexes halfvec of 1 to {MAX_INDEXED_DIMENSIONS} dimensions"
        )
    return dimensions


def vector_cast(column: str, dimensions: int) -> str:
    """``<column>::halfvec(<dimensions>)``: the expression the model's index is on, repeated by queries."""
    return f"{_checked(column)}::halfvec({check_dimensions(dimensions)})"


def hnsw_index_sql(index: str, table: str, column: str, dimensions: int, *, model_id: int | None = None) -> str:
    """``CREATE INDEX IF NOT EXISTS`` for an HNSW cosine index on *column* cast to the model's size.

    With *model_id*, a partial index ``WHERE model_id = <id>``: one index per
    model on a table whose models share a partition.
    """
    predicate = f" WHERE model_id = {int(model_id)}" if model_id is not None else ""
    return (
        f"CREATE INDEX IF NOT EXISTS {_checked(index)} ON {_checked(table)} "
        f"USING hnsw (({vector_cast(column, dimensions)}) halfvec_cosine_ops){predicate}"
    )


@dataclass(frozen=True, slots=True)
class ModelVectorTable:
    """A table partitioned by list on *key*, one partition and one HNSW index per model."""

    #: The partitioned table (qualified when not in ``public``).
    parent: str
    #: The ``halfvec`` column the index is on.
    column: str
    #: The partition key: the model id.
    key: str = "model_id"
    #: The tables the foreign keys point at, in the order the application writes them. Attaching or
    #: detaching a partition locks them against writes (``SHARE ROW EXCLUSIVE``); taking them all up
    #: front, in that order, means waiting once and never holding one a writer needs while waiting
    #: for another that writer holds (a deadlock).
    locks_first: tuple[str, ...] = ()

    def partition(self, model_id: int) -> str:
        """The model's partition: ``<parent>_m<id>``, in the parent's schema."""
        return _checked(f"{self.parent}_m{int(model_id)}")

    def index(self, model_id: int) -> str:
        """The name of the model's HNSW index (unqualified, as ``CREATE INDEX`` takes it)."""
        _schema, name = _schema_and_name(self.parent)
        return _checked(f"ix_{name}_m{int(model_id)}_hnsw")

    def qualified_index(self, model_id: int) -> str:
        """The index name with the parent's schema, for ``to_regclass`` and ``DROP INDEX``."""
        schema, _name = _schema_and_name(self.parent)
        return f"{schema}.{self.index(model_id)}" if schema else self.index(model_id)

    def index_sql(self, model_id: int, dimensions: int) -> str:
        """``CREATE INDEX IF NOT EXISTS`` of the model's HNSW index on its partition."""
        return hnsw_index_sql(self.index(model_id), self.partition(model_id), self.column, dimensions)


async def _exists(session: AsyncSession, name: str) -> bool:
    """Whether the table or index *name* exists, as committed when this statement starts.

    Reads ``pg_class`` rather than ``to_regclass``: the latter answers from the
    backend's catalog cache, which a transaction that waited on an advisory lock
    has not refreshed, so it would miss a partition another call just created.
    """
    schema, bare = _schema_and_name(name)
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE c.relname = :name AND n.nspname = coalesce(:schema, current_schema()))"
            ),
            {"name": bare, "schema": schema},
        )
    )


async def _lock(session: AsyncSession, table: ModelVectorTable, model_id: int) -> None:
    """Wait for the transaction-level advisory lock of *table* and *model_id*."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
        {"namespace": ADVISORY_NAMESPACE, "key": f"{table.parent}:{int(model_id)}"},
    )


@asynccontextmanager
async def _lock_timeout(session: AsyncSession, what: str) -> AsyncIterator[None]:
    """Run the block with :data:`LOCK_TIMEOUT`; the caller's own setting is put back after it."""
    previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": LOCK_TIMEOUT})
    try:
        yield
    except DBAPIError as exc:
        if "lock timeout" in str(exc):
            raise VectorStorageBusyError(f"{what}: a table lock was busy for {LOCK_TIMEOUT}; try again") from exc
        raise
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})


async def _lock_tables(session: AsyncSession, names: tuple[str, ...], mode: str) -> None:
    if names:
        await session.execute(text(f"LOCK TABLE {', '.join(_checked(n) for n in names)} IN {mode} MODE"))


async def _set_index_memory(session: AsyncSession) -> None:
    await session.execute(
        text(
            "SELECT set_config('maintenance_work_mem', :memory, true),"
            " set_config('max_parallel_maintenance_workers', '0', true)"
        ),
        {"memory": INDEX_BUILD_MEMORY},
    )


async def ensure_partition(
    session: AsyncSession, table: ModelVectorTable, model_id: int, dimensions: int, *, build_index: bool = True
) -> bool:
    """Create the partition of *model_id* and its index where missing; True when anything was created.

    Runs in the caller's transaction: the partition and its index appear when
    it commits. Raises :class:`VectorStorageError` for a size pgvector cannot
    index, before anything is created. With *build_index* False, an index
    missing on an existing partition is only logged: building it over the rows
    blocks writes to the partition for as long as the build takes. The caller
    must not have written to the ``locks_first`` tables earlier in its
    transaction, or the lock order no longer prevents a deadlock.
    """
    check_dimensions(dimensions)
    partition, index = table.partition(model_id), table.qualified_index(model_id)
    if await _exists(session, partition) and await _exists(session, index):
        return False
    await _lock(session, table, model_id)
    created = False
    if not await _exists(session, partition):
        async with _lock_timeout(session, f"creating {partition}"):
            await _lock_tables(session, table.locks_first, "SHARE ROW EXCLUSIVE")
            await session.execute(
                text(
                    f"CREATE TABLE {partition} (LIKE {_checked(table.parent)} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
                )
            )
            await session.execute(
                text(
                    f"ALTER TABLE {_checked(table.parent)} ATTACH PARTITION {partition} FOR VALUES IN ({int(model_id)})"
                )
            )
        created = True
    if not await _exists(session, index):
        if not (created or build_index):
            logger.warning("Vector index %s is missing; a backfill of the model builds it", index)
            return False
        await _set_index_memory(session)
        await session.execute(text(table.index_sql(model_id, dimensions)))
        created = True
    if created:
        logger.info("Created vector storage %s (%d dimensions) with index %s", partition, dimensions, index)
    return created


async def drop_partition(session: AsyncSession, table: ModelVectorTable, model_id: int) -> bool:
    """Detach and drop the partition of *model_id* with its rows and index; True when it existed."""
    partition = table.partition(model_id)
    await _lock(session, table, model_id)
    if not await _exists(session, partition):
        return False
    async with _lock_timeout(session, f"dropping {partition}"):
        await _lock_tables(session, table.locks_first, "SHARE ROW EXCLUSIVE")
        await _lock_tables(session, (table.parent,), "ACCESS EXCLUSIVE")
        await session.execute(text(f"ALTER TABLE {_checked(table.parent)} DETACH PARTITION {partition}"))
        await session.execute(text(f"DROP TABLE {partition}"))
    logger.info("Dropped vector storage %s", partition)
    return True
