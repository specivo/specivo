"""The partition registry, and the monthly partitions of ``security_audit_logs``.

:func:`registry` lists every sibling group whose month partitions are
managed (:mod:`specivo.core.partitioning` does the DDL): the audit log
(:data:`AUDIT_LOG`) and one group per conversation kind, which the
conversations package defines (``conversations.api.partition_groups``).
The conversation groups are kept by the conversations task
(``specivo.services.conversation_partitions``).

`:func:`known_partitioned_tables` also names the partitioned tables whose
partitions are not months, each with the module that owns them: the hash
partitions of ``conv.message_keys`` (a fixed set, nothing to manage) and the
vector tables, list partitioned per embedding model by
:mod:`specivo.search.vectors`. A partitioned table that none of these names
is a table nobody manages (the integration test of the registry fails on it).

The audit log:

Each partition covers one calendar month and is named
``security_audit_logs_YYYY_MM``. A default partition catches rows no monthly
partition covers (for example on a fresh install, before the first run).

- :func:`ensure_partitions` creates the current month and the next months.
  Every month is created standalone and then attached (a lighter lock on
  the parent than ``CREATE TABLE ... PARTITION OF``); rows of the month that
  already sit in the default partition are moved in before the attach.
  Each month runs in its own savepoint, so one failure does not stop the
  others.
- :func:`prune_partitions` detaches and drops monthly partitions that ended
  before the retention cutoff and deletes older rows from the default
  partition, each statement in a transaction of its own (autocommit). A
  table without a default partition is detached ``CONCURRENTLY``; the audit
  table has one, so its partitions are detached the plain way, with a short
  lock wait (:data:`DETACH_LOCK_TIMEOUT`).

Both wait a bounded time for a lock on the parent table and give up
otherwise; the daily task tries again the next day.
"""

from __future__ import annotations

import logging
import re
from datetime import date

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.core import partitioning
from specivo.core.partitioning import MonthTable, SiblingGroup
from specivo.search import vectors

logger = logging.getLogger(__name__)

PARENT_TABLE = "security_audit_logs"
DEFAULT_PARTITION = "security_audit_logs_default"
_MONTHLY_PARTITION = re.compile(r"^security_audit_logs_(\d{4})_(\d{2})$")
#: Longest the retention waits for a lock: a plain detach queues audit writes behind it while it waits.
DETACH_LOCK_TIMEOUT = "1s"
#: Longest a concurrent detach (or its FINALIZE) waits. Its wait holds nobody up, but it waits for every
#: transaction older than its first step, anywhere in the database, so a short limit would rarely be met.
CONCURRENT_DETACH_LOCK_TIMEOUT = "5min"


def _add_months(day: date, months: int) -> date:
    """The first day of the month *months* after (or before) *day*'s month."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _partition_name(month: date) -> str:
    return f"{PARENT_TABLE}_{month.year}_{month.month:02d}"


def _bounds(month: date) -> tuple[str, str]:
    # Literals: read in the database's timezone, like the partition bounds. A bound
    # parameter would be read in this process's, and could miss a row near the month's edge.
    return month.isoformat(), _add_months(month, 1).isoformat()


#: The audit log in the partition registry: one table by month of ``created_at``; only the months asked for.
AUDIT_LOG = SiblingGroup(
    key=PARENT_TABLE,
    tables=(
        MonthTable(
            parent=PARENT_TABLE, key="created_at", default=DEFAULT_PARTITION, name=_partition_name, bounds=_bounds
        ),
    ),
)


def registry() -> list[SiblingGroup]:
    """Every sibling group whose months are managed: the audit log, and each conversation kind."""
    return [AUDIT_LOG, *conversations.partition_groups()]


def partitioned_tables_owned_elsewhere() -> dict[str, tuple[str, ...]]:
    """The partitioned tables whose partitions are not months, by the module that owns them."""
    return {
        conversations.__name__: conversations.FIXED_PARTITIONED_TABLES,  # hash, a fixed set
        vectors.__name__: vectors.PARTITIONED_TABLES,  # list, one partition per embedding model
    }


def known_partitioned_tables() -> set[str]:
    """The qualified names of every partitioned table with a known owner: the registry's months, or another module."""
    names = {table.parent for group in registry() for table in group.tables}
    names |= {table.level.root for group in registry() for table in group.tables if table.level}
    names |= {name for tables in partitioned_tables_owned_elsewhere().values() for name in tables}
    return {name if "." in name else f"public.{name}" for name in names}


async def ensure_partitions(
    session: AsyncSession,
    months_ahead: int = 3,
    *,
    today: date | None = None,
) -> list[str]:
    """Create the monthly partitions for the current month plus *months_ahead* months.

    Returns the names of the partitions created. A month that fails (a lock
    it cannot get, an overlapping table) is logged and skipped; the next run
    tries it again. The caller commits.
    """
    first = _add_months(today or date.today(), 0)
    return await partitioning.ensure(session, AUDIT_LOG, [_add_months(first, n) for n in range(months_ahead + 1)])


async def prune_partitions(
    engine: AsyncEngine,
    months: int,
    *,
    today: date | None = None,
) -> list[str]:
    """Drop audit data older than *months* whole months before the current one.

    The cutoff is the first day of the current month minus *months* months:
    with 12, everything before the same month a year ago goes. A monthly
    partition goes when its upper bound is at or before the cutoff; rows
    older than the cutoff in the default partition are deleted. ``0`` keeps
    everything. Returns the names of the partitions dropped.

    Runs on a connection of its own in autocommit, so every statement is a
    transaction of its own and no lock outlives it. A partition is detached
    as :func:`_detach` says, then dropped (which locks the detached table
    only). Each lock wait is bounded (:data:`DETACH_LOCK_TIMEOUT`, or
    :data:`CONCURRENT_DETACH_LOCK_TIMEOUT` for a concurrent detach); a
    partition that stays busy is tried again by the next daily run.
    """
    if months <= 0:
        return []
    cutoff = _add_months(today or date.today(), -months)
    dropped: list[str] = []
    async with engine.connect() as connection:
        conn = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await _set_lock_timeout(conn, DETACH_LOCK_TIMEOUT)
        try:
            concurrently = not await _has_default_partition(conn)
            for name in await _expired_partitions(conn, cutoff):
                if await _detach_and_drop(conn, name, concurrently=concurrently):
                    dropped.append(name)
                    logger.info("Dropped audit partition %s (retention %d months)", name, months)
            await _prune_default(conn, cutoff)
        finally:
            await conn.execute(text("RESET lock_timeout"))
    return dropped


async def _expired_partitions(conn: AsyncConnection, cutoff: date) -> list[str]:
    """The monthly partitions (attached or pending detach) that end at or before *cutoff*, pending ones first.

    PostgreSQL detaches one partition of a table concurrently at a time, so a
    detach a past run left pending is finished before the next one starts.
    """
    rows = await conn.execute(
        text(
            "SELECT child.relname, i.inhdetachpending FROM pg_inherits i "
            "JOIN pg_class child ON child.oid = i.inhrelid "
            "WHERE i.inhparent = to_regclass(:parent) ORDER BY i.inhdetachpending DESC, child.relname"
        ),
        {"parent": PARENT_TABLE},
    )
    expired: list[str] = []
    for name, _pending in rows:
        match = _MONTHLY_PARTITION.match(name)
        if match is not None and _add_months(date(int(match[1]), int(match[2]), 1), 1) <= cutoff:
            expired.append(str(name))
    return expired


async def _has_default_partition(conn: AsyncConnection) -> bool:
    """Whether the audit table has a default partition, which a concurrent detach refuses."""
    return bool(
        await conn.scalar(
            text("SELECT partdefid <> 0 FROM pg_partitioned_table WHERE partrelid = to_regclass(:parent)"),
            {"parent": PARENT_TABLE},
        )
    )


async def _is_pending_detach(conn: AsyncConnection, name: str) -> bool:
    return bool(
        await conn.scalar(
            text("SELECT inhdetachpending FROM pg_inherits WHERE inhrelid = to_regclass(:name)"), {"name": name}
        )
    )


async def _detach(conn: AsyncConnection, name: str, *, concurrently: bool) -> None:
    """Detach the partition *name* (*conn* is in autocommit).

    - Pending detach (an earlier concurrent detach was interrupted after its
      first transaction): ``... FINALIZE`` completes it.
    - No default partition (*concurrently*): ``DETACH PARTITION ...
      CONCURRENTLY`` takes ``SHARE UPDATE EXCLUSIVE`` on the parent, so audit
      writes and reads go on while it waits; its second step waits for every
      transaction older than its first, up to
      :data:`CONCURRENT_DETACH_LOCK_TIMEOUT`. Interrupted, it leaves the
      partition pending detach for the next run.
    - With a default partition, which a concurrent detach refuses (the audit
      table has one, to catch rows no month covers): a plain detach, whose
      ``ACCESS EXCLUSIVE`` lock on the parent makes audit writes queue behind
      it while it waits. The wait is bounded by :data:`DETACH_LOCK_TIMEOUT`
      and the lock is held for that one statement only.
    """
    pending = await _is_pending_detach(conn, name)
    if not (pending or concurrently):
        await conn.execute(text(f"ALTER TABLE {PARENT_TABLE} DETACH PARTITION {name}"))
        return
    if pending:
        logger.info("Finishing the interrupted detach of audit partition %s", name)
    mode = "FINALIZE" if pending else "CONCURRENTLY"
    await _set_lock_timeout(conn, CONCURRENT_DETACH_LOCK_TIMEOUT)
    try:
        await conn.execute(text(f"ALTER TABLE {PARENT_TABLE} DETACH PARTITION {name} {mode}"))
    finally:
        await _set_lock_timeout(conn, DETACH_LOCK_TIMEOUT)


async def _set_lock_timeout(conn: AsyncConnection, value: str) -> None:
    await conn.execute(text("SELECT set_config('lock_timeout', :value, false)"), {"value": value})


async def _detach_and_drop(conn: AsyncConnection, name: str, *, concurrently: bool) -> bool:
    """Detach and drop the partition *name*; False when it stayed busy (logged, retried by the next run)."""
    try:
        await _detach(conn, name, concurrently=concurrently)
        await conn.execute(text(f"DROP TABLE {name}"))
    except DBAPIError as exc:
        logger.warning("Could not drop audit partition %s, will retry tomorrow: %s", name, exc)
        return False
    return True


async def _prune_default(conn: AsyncConnection, cutoff: date) -> None:
    """Delete the rows older than *cutoff* from the default partition (*conn* is in autocommit)."""
    try:
        result = await conn.execute(
            text(f"DELETE FROM {DEFAULT_PARTITION} WHERE created_at < :cutoff"),  # constant name  # noqa: S608
            {"cutoff": cutoff},
        )
    except DBAPIError as exc:
        logger.warning("Could not prune the default audit partition, will retry tomorrow: %s", exc)
        return
    deleted = getattr(result, "rowcount", 0) or 0
    if deleted:
        logger.info("Deleted %d audit rows older than %s from the default partition", deleted, cutoff)
