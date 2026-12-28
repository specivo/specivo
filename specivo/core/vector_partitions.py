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
- :func:`retire_partition` detaches it with ``DETACH PARTITION ... CONCURRENTLY``
  (``SHARE UPDATE EXCLUSIVE`` on the parent: searches go on), then drops it.
  It runs outside any transaction, so a model is retired by a Celery task,
  never inside a request. An interrupted detach leaves the partition "pending
  detach"; the next call finishes it with ``... FINALIZE``. The end of the
  detach, and the drop, still take ``SHARE ROW EXCLUSIVE`` on the tables the
  foreign keys point at (PostgreSQL moves the foreign keys' triggers): writes
  to those tables wait behind it, for at most :data:`RETIRE_LOCK_TIMEOUT`.
- :func:`drop_partition` detaches and drops it inside the caller's
  transaction, with ``ACCESS EXCLUSIVE`` on the parent (searches queue behind
  it): for tests, and for a parent that has a default partition, which a
  concurrent detach refuses.
- Both lock the tables the foreign keys point at first, in the application's
  write order (:attr:`ModelVectorTable.locks_first`), so they wait once and
  cannot deadlock with a writer. Those locks stop content writes until the
  caller's transaction ends: keep it short. Each waits at most
  :data:`LOCK_TIMEOUT` and then raises :class:`VectorStorageBusyError`.
- :func:`build_index_concurrently` builds a partition's index with ``CREATE
  INDEX CONCURRENTLY`` after a bulk load (a model being built is backfilled
  into a partition without an index, which is several times faster than
  inserting into a live graph); :func:`index_validity` says whether the index
  is there and valid.
- :func:`ensure_shared_index` and :func:`drop_shared_index` are for a table
  whose models share partitions (the embeddings of conversations): one partial
  index per model on the partitioned table itself.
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
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.core.lock_namespaces import LockNamespace
from specivo.core.lock_timeout import local_lock_timeout
from specivo.core.vector_settings import get_vector_index_settings

logger = logging.getLogger(__name__)

#: The largest ``halfvec`` pgvector indexes with HNSW.
MAX_INDEXED_DIMENSIONS = 4000
#: The first key of the advisory locks taken while a partition is created or dropped.
ADVISORY_NAMESPACE = int(LockNamespace.VECTOR_PARTITIONS)
#: How long creating or dropping a partition waits for each table lock. While it waits, content
#: writes (and, for a drop, searches) queue behind it, so it gives up rather than stall them.
LOCK_TIMEOUT = "10s"
#: The same for each step of a retire (:func:`retire_partition`), shorter: a retire is not urgent and is
#: tried again later, while a write it holds up is someone saving their work.
RETIRE_LOCK_TIMEOUT = "3s"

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
    async with local_lock_timeout(session, LOCK_TIMEOUT):
        try:
            yield
        except DBAPIError as exc:
            if "lock timeout" in str(exc):
                raise VectorStorageBusyError(f"{what}: a table lock was busy for {LOCK_TIMEOUT}; try again") from exc
            raise


async def _lock_tables(session: AsyncSession, names: tuple[str, ...], mode: str) -> None:
    if names:
        await session.execute(text(f"LOCK TABLE {', '.join(_checked(n) for n in names)} IN {mode} MODE"))


async def _set_index_memory(session: AsyncSession) -> None:
    """The build memory and parallel workers of an index build, for this transaction (:mod:`vector_settings`)."""
    settings = get_vector_index_settings()
    await session.execute(
        text(
            "SELECT set_config('maintenance_work_mem', :memory, true),"
            " set_config('max_parallel_maintenance_workers', :workers, true)"
        ),
        {
            "memory": settings.vector_index_build_memory,
            "workers": str(settings.vector_index_build_parallel_workers),
        },
    )


async def ensure_partition(
    session: AsyncSession,
    table: ModelVectorTable,
    model_id: int,
    dimensions: int,
    *,
    build_index: bool = True,
    defer_index: bool = False,
) -> bool:
    """Create the partition of *model_id* and its index where missing; True when anything was created.

    Runs in the caller's transaction: the partition and its index appear when
    it commits. Raises :class:`VectorStorageError` for a size pgvector cannot
    index, before anything is created. With *build_index* False, an index
    missing on an existing partition is only logged: building it over the rows
    blocks writes to the partition for as long as the build takes. With
    *defer_index* no index is built at all, not even on a new partition: a
    model being built gets it after its backfill (:func:`build_index_concurrently`).
    The caller must not have written to the ``locks_first`` tables earlier in its
    transaction, or the lock order no longer prevents a deadlock.
    """
    check_dimensions(dimensions)
    partition, index = table.partition(model_id), table.qualified_index(model_id)
    if await _exists(session, partition) and (defer_index or await _exists(session, index)):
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
    if not defer_index and not await _exists(session, index):
        if not (created or build_index):
            logger.warning("Vector index %s is missing; a backfill of the model builds it", index)
            return False
        await _set_index_memory(session)
        await session.execute(text(table.index_sql(model_id, dimensions)))
        created = True
    if created:
        logger.info("Created vector storage %s (%d dimensions) with index %s", partition, dimensions, index)
    return created


@dataclass(frozen=True, slots=True)
class SharedIndex:
    """The HNSW index of one model on a table whose models share partitions (kinds, months)."""

    table: str
    name: str
    column: str
    model_id: int
    dimensions: int

    @property
    def qualified(self) -> str:
        schema, _bare = _schema_and_name(self.table)
        return f"{schema}.{self.name}" if schema else self.name


async def ensure_shared_index(session: AsyncSession, index: SharedIndex) -> bool:
    """Create the partial index on the partitioned table itself where it is missing; True when it was.

    PostgreSQL keeps one on every leaf, and makes it on a partition attached
    later. Writes to the table wait until the caller commits, so it is made
    before the model has rows there. Raises :class:`VectorStorageBusyError`
    when a lock stayed busy.
    """
    check_dimensions(index.dimensions)
    if await _exists(session, index.qualified):
        return False
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
        {"namespace": ADVISORY_NAMESPACE, "key": f"{index.table}:{int(index.model_id)}"},
    )
    if await _exists(session, index.qualified):
        return False
    await _set_index_memory(session)
    async with _lock_timeout(session, f"creating {index.qualified}"):
        await session.execute(
            text(hnsw_index_sql(index.name, index.table, index.column, index.dimensions, model_id=index.model_id))
        )
    logger.info("Created the vector index %s", index.qualified)
    return True


async def drop_shared_index(session: AsyncSession, table: str, name: str) -> bool:
    """Drop a :class:`SharedIndex` and those of its partitions; True when it existed. The caller commits."""
    qualified = SharedIndex(table, name, "", 0, 0).qualified
    if not await _exists(session, qualified):
        return False
    async with _lock_timeout(session, f"dropping {qualified}"):
        await session.execute(text(f"DROP INDEX IF EXISTS {_checked(qualified)}"))
    return True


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


async def index_validity(conn: AsyncConnection | AsyncSession, table: ModelVectorTable, model_id: int) -> bool | None:
    """Whether *model_id*'s index on *table* is valid: None when it does not exist, False when a build failed."""
    schema, bare = _schema_and_name(table.qualified_index(model_id))
    valid = await conn.scalar(
        text(
            "SELECT x.indisvalid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " JOIN pg_index x ON x.indexrelid = c.oid"
            " WHERE c.relname = :name AND n.nspname = coalesce(:schema, current_schema())"
        ),
        {"name": bare, "schema": schema},
    )
    return None if valid is None else bool(valid)


async def build_index_concurrently(
    engine: AsyncEngine, table: ModelVectorTable, model_id: int, dimensions: int
) -> bool:
    """Build *model_id*'s HNSW index on its partition without blocking writes; True when it built one.

    ``CREATE INDEX CONCURRENTLY`` on a connection of its own, in autocommit,
    with the build memory of :mod:`specivo.core.vector_settings`. An invalid
    index left by an interrupted build is dropped first. Holds the session
    advisory lock of the table and model, so a drop of the partition waits.
    Raises :class:`VectorStorageError` when the partition is not attached.
    """
    check_dimensions(dimensions)
    partition = table.partition(model_id)
    settings = get_vector_index_settings()
    key = {"namespace": ADVISORY_NAMESPACE, "key": f"{table.parent}:{int(model_id)}"}
    async with engine.connect() as connection:
        conn = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text("SELECT pg_advisory_lock(:namespace, hashtext(:key))"), key)
        try:
            if await partition_state(conn, table, model_id) is not PartitionState.ATTACHED:
                raise VectorStorageError(f"{partition} is not an attached partition; its index cannot be built")
            validity = await index_validity(conn, table, model_id)
            if validity:
                return False
            if validity is False:
                logger.warning("Dropping the invalid index %s left by an interrupted build", table.index(model_id))
                await conn.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {table.qualified_index(model_id)}"))
            await conn.execute(
                text(
                    "SELECT set_config('maintenance_work_mem', :memory, false),"
                    " set_config('max_parallel_maintenance_workers', :workers, false)"
                ),
                {
                    "memory": settings.vector_index_build_memory,
                    "workers": str(settings.vector_index_build_parallel_workers),
                },
            )
            statement = table.index_sql(model_id, dimensions).replace("CREATE INDEX ", "CREATE INDEX CONCURRENTLY ", 1)
            await conn.execute(text(statement))
        finally:
            await conn.execute(text("RESET maintenance_work_mem"))
            await conn.execute(text("RESET max_parallel_maintenance_workers"))
            await conn.execute(text("SELECT pg_advisory_unlock(:namespace, hashtext(:key))"), key)
    logger.info("Built vector index %s on %s", table.index(model_id), partition)
    return True


class PartitionState(StrEnum):
    """Where a model's partition stands between attached and dropped."""

    MISSING = "missing"
    ATTACHED = "attached"
    #: A concurrent detach was interrupted after its first transaction: ``... FINALIZE`` completes it.
    DETACH_PENDING = "detach_pending"
    #: Detached, not yet dropped.
    DETACHED = "detached"


#: Errors of a statement that lost to other sessions and may succeed later: a lock it waited for too
#: long, a deadlock it was chosen to break, another partition of the parent still pending detach
#: (PostgreSQL detaches one partition of a table concurrently at a time).
_BUSY_ERRORS = ("lock timeout", "deadlock detected", "pending detach")


async def partition_state(
    conn: AsyncConnection | AsyncSession, table: ModelVectorTable, model_id: int
) -> PartitionState:
    """The state of *model_id*'s partition of *table*, as committed when this statement starts."""
    schema, bare = _schema_and_name(table.partition(model_id))
    row = (
        await conn.execute(
            text(
                "SELECT i.inhrelid IS NOT NULL AS attached, coalesce(i.inhdetachpending, false) AS pending"
                " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                " LEFT JOIN pg_inherits i ON i.inhrelid = c.oid"
                " WHERE c.relname = :name AND n.nspname = coalesce(:schema, current_schema())"
            ),
            {"name": bare, "schema": schema},
        )
    ).first()
    if row is None:
        return PartitionState.MISSING
    if row.pending:
        return PartitionState.DETACH_PENDING
    return PartitionState.ATTACHED if row.attached else PartitionState.DETACHED


async def has_default_partition(conn: AsyncConnection | AsyncSession, table: ModelVectorTable) -> bool:
    """Whether *table* has a default partition (a concurrent detach is then refused)."""
    return bool(
        await conn.scalar(
            text("SELECT partdefid <> 0 FROM pg_partitioned_table WHERE partrelid = to_regclass(:parent)"),
            {"parent": _checked(table.parent)},
        )
    )


@asynccontextmanager
async def _busy_as(what: str) -> AsyncIterator[None]:
    """Turn an error of a statement that lost to other sessions into :class:`VectorStorageBusyError`."""
    try:
        yield
    except DBAPIError as exc:
        if any(marker in str(exc) for marker in _BUSY_ERRORS):
            raise VectorStorageBusyError(f"{what}: the tables were busy; try again") from exc
        raise


async def retire_partition(engine: AsyncEngine, table: ModelVectorTable, model_id: int) -> bool:
    """Detach *model_id*'s partition of *table* concurrently and drop it; True when it existed.

    Runs on connections of its own, outside any transaction: ``DETACH
    PARTITION ... CONCURRENTLY`` commits a first transaction that marks the
    partition pending detach (new queries stop reading it), waits for the
    transactions that still use the parent, then completes in a second one.
    The parent is locked ``SHARE UPDATE EXCLUSIVE`` only, so searches carry
    on. That second transaction, like the drop after it, also locks the tables
    the foreign keys point at (``locks_first``) ``SHARE ROW EXCLUSIVE``:
    PostgreSQL gives the detached table foreign key triggers of its own. It
    waits for writers of those tables that are in a transaction, and writers
    that come meanwhile wait behind it. Every wait is bounded by
    :data:`RETIRE_LOCK_TIMEOUT`; one that runs out raises
    :class:`VectorStorageBusyError` and leaves the partition attached or
    pending detach, which the next call picks up (``... FINALIZE``).

    PostgreSQL detaches one partition of a parent concurrently at a time:
    another model's partition left pending detach (its retire was
    interrupted) is finished first, since only a retire leaves one.

    The session-level advisory lock of the table and model keeps
    :func:`ensure_partition` from re-creating the partition meanwhile.
    """
    partition = table.partition(model_id)
    async with engine.connect() as connection:
        conn = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text("SELECT set_config('lock_timeout', :value, false)"), {"value": RETIRE_LOCK_TIMEOUT})
        key = {"namespace": ADVISORY_NAMESPACE, "key": f"{table.parent}:{int(model_id)}"}
        try:
            async with _busy_as(f"retiring {partition}"):
                await conn.execute(text("SELECT pg_advisory_lock(:namespace, hashtext(:key))"), key)
            try:
                state = await partition_state(conn, table, model_id)
                if state is PartitionState.MISSING:
                    return False
                await _detach(engine, conn, table, model_id, state)
                await _drop_detached(engine, table, partition)
            finally:
                await conn.execute(text("SELECT pg_advisory_unlock(:namespace, hashtext(:key))"), key)
        finally:
            await conn.execute(text("RESET lock_timeout"))
    logger.info("Dropped vector storage %s", partition)
    return True


async def _detach(
    engine: AsyncEngine, conn: AsyncConnection, table: ModelVectorTable, model_id: int, state: PartitionState
) -> None:
    """Bring an attached or pending partition to detached (*conn* is in autocommit)."""
    partition, parent = table.partition(model_id), _checked(table.parent)
    async with _busy_as(f"detaching {partition}"):
        if state is PartitionState.DETACH_PENDING:
            logger.info("Finishing the interrupted detach of %s", partition)
            await conn.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {partition} FINALIZE"))
        elif state is PartitionState.ATTACHED and await has_default_partition(conn, table):
            # A concurrent detach is refused here: detach the old way, in a short transaction.
            logger.warning("%s has a default partition; detaching %s with an exclusive lock", parent, partition)
            async with engine.begin() as tx, AsyncSession(bind=tx) as session:
                await _set_local_lock_timeout(session, RETIRE_LOCK_TIMEOUT)
                await _lock_tables(session, table.locks_first, "SHARE ROW EXCLUSIVE")
                await session.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {partition}"))
        elif state is PartitionState.ATTACHED:
            for other in await _pending_detach(conn, table):
                logger.warning("Finishing the interrupted detach of %s before detaching %s", other, partition)
                await conn.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {other} FINALIZE"))
            await conn.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {partition} CONCURRENTLY"))


async def _pending_detach(conn: AsyncConnection, table: ModelVectorTable) -> list[str]:
    """The partitions of *table* left pending detach, which a concurrent detach of another must finish first.

    Only model partitions (``<parent>_m<id>``): a retire leaves those. Any
    other one raises :class:`VectorStorageError`, as it is not ours to finish.
    """
    schema, bare = _schema_and_name(_checked(table.parent))
    rows = await conn.execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " JOIN pg_class p ON p.oid = i.inhparent JOIN pg_namespace n ON n.oid = p.relnamespace"
            " WHERE i.inhdetachpending AND p.relname = :parent AND n.nspname = coalesce(:schema, current_schema())"
        ),
        {"parent": bare, "schema": schema},
    )
    names = [str(name) for (name,) in rows]
    ours = re.compile(rf"^{re.escape(bare)}_m[0-9]+$")
    if foreign := [name for name in names if not ours.match(name)]:
        raise VectorStorageError(
            f"{table.parent} has a partition pending detach that is not a model's ({', '.join(foreign)}): "
            "finish it with ALTER TABLE ... DETACH PARTITION ... FINALIZE"
        )
    return [_checked(f"{schema}.{name}" if schema else name) for name in names]


async def _drop_detached(engine: AsyncEngine, table: ModelVectorTable, partition: str) -> None:
    """Drop the detached *partition* in a transaction that takes the ``locks_first`` tables first."""
    async with _busy_as(f"dropping {partition}"), engine.begin() as tx, AsyncSession(bind=tx) as session:
        await _set_local_lock_timeout(session, RETIRE_LOCK_TIMEOUT)
        await _lock_tables(session, table.locks_first, "SHARE ROW EXCLUSIVE")
        await session.execute(text(f"DROP TABLE IF EXISTS {partition}"))


async def _set_local_lock_timeout(session: AsyncSession, value: str = LOCK_TIMEOUT) -> None:
    await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": value})
