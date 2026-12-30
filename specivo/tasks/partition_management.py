"""The partition registry, and the monthly partitions of ``security_audit_logs``.

:func:`registry` lists every sibling group whose month partitions are
managed (:mod:`specivo.core.partitioning` does the DDL): the audit log
(:data:`AUDIT_LOG`), one group per conversation kind and the ingest batches,
which the conversations package defines (``conversations.api.partition_groups``,
``conversations.api.ingest_batch_group``).
The conversation groups are kept by the conversations task
(``specivo.services.conversation_partitions``).

`:func:`known_partitioned_tables` also names the partitioned tables whose
partitions are not months, each with the module that owns them: the hash
partitions of ``conv.message_keys`` (a fixed set, nothing to manage) and the
vector tables, list partitioned per embedding model by
:mod:`specivo.search.vectors`. A partitioned table that none of these names
is a table nobody manages (the integration test of the registry fails on it).

The audit log:

Each partition covers one calendar month in UTC (from ``'YYYY-MM-01 00:00+00'``,
whatever the session's time zone), counted from the current UTC month, and is named
``security_audit_logs_YYYY_MM``. A default partition catches rows no monthly
partition covers (for example on a fresh install, before the first run).

- :func:`ensure_partitions` creates the current month and the next months.
  Every month is created standalone and then attached (a lighter lock on
  the parent than ``CREATE TABLE ... PARTITION OF``); rows of the month that
  already sit in the default partition are moved in before the attach.
  Each month runs in its own savepoint, so one failure does not stop the
  others.
- :func:`prune_partitions` detaches and drops monthly partitions that ended
  before the retention cutoff (and monthly tables left detached), and
  deletes older rows from the default partition, each statement in a
  transaction of its own (autocommit). The default partition rules out
  ``DETACH ... CONCURRENTLY``, so a month is detached the plain way, with a
  short lock wait (:data:`DETACH_LOCK_TIMEOUT`).

Both wait a bounded time for a lock on the parent table and give up
otherwise; the daily task tries again the next day.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.core import partitioning
from specivo.core.ai_usage_partitions import AI_USAGE
from specivo.core.partitioning import ADVISORY_NAMESPACE, MonthTable, SiblingGroup
from specivo.core.redis import REDIS_ERRORS, get_redis
from specivo.search import vectors

logger = logging.getLogger(__name__)

PARENT_TABLE = "security_audit_logs"
DEFAULT_PARTITION = "security_audit_logs_default"
_MONTHLY_PARTITION = re.compile(r"security_audit_logs_(\d{4})_(\d{2})")
#: Longest the retention waits for a lock: a plain detach queues audit writes behind it while it waits.
DETACH_LOCK_TIMEOUT = "1s"
#: Longest a FINALIZE of a leftover pending detach waits. It holds nobody up, but it waits for every
#: transaction older than the interrupted detach, anywhere in the database.
FINALIZE_LOCK_TIMEOUT = "5min"


def _add_months(day: date, months: int) -> date:
    """The first day of the month *months* after (or before) *day*'s month."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _partition_name(month: date) -> str:
    return f"{PARENT_TABLE}_{month.year}_{month.month:02d}"


def _utc_midnight(day: date) -> str:
    """*day*'s first instant in UTC as a ``timestamptz`` literal, read the same in any session time zone."""
    return f"{day.isoformat()} 00:00+00"


def _bounds(month: date) -> tuple[str, str]:
    """A month of the audit log: from its first instant in UTC to the next month's.

    Months created before 0.19.0 were bounded by date literals, read in the
    session's time zone. They keep their bounds; a new month next to one of
    them starts (or ends) where it ends (``adjoins``), so no range overlaps
    and none is left out. On a database in UTC (the bundled one) the two
    are the same.
    """
    return _utc_midnight(month), _utc_midnight(_add_months(month, 1))


def _this_month() -> date:
    """The first day of the current UTC month."""
    return datetime.now(UTC).date().replace(day=1)


#: The audit log in the partition registry: one table by month of ``created_at``; only the months asked for.
AUDIT_LOG = SiblingGroup(
    key=PARENT_TABLE,
    tables=(
        MonthTable(
            parent=PARENT_TABLE,
            key="created_at",
            default=DEFAULT_PARTITION,
            name=_partition_name,
            bounds=_bounds,
            adjoins=True,
        ),
    ),
)


async def ensure_ai_usage_partitions(session: AsyncSession, *, today: date | None = None) -> list[str]:
    """Create this month's usage partition and the next three, with no raw-data retention."""
    first = _add_months(today or _this_month(), 0)
    created = await partitioning.ensure(session, AI_USAGE, [_add_months(first, n) for n in range(4)], commit=True)
    await _warn_on_default_usage(session, datetime.now(UTC).date())
    return created


async def _warn_on_default_usage(session: AsyncSession, day: date) -> None:
    if not await session.scalar(text("SELECT EXISTS (SELECT FROM ai_usage_entries_default)")):
        return
    try:
        redis = await get_redis()
        first = await redis.set(f"specivo:ai-usage:default-partition-warning:{day.isoformat()}", "1", nx=True, ex=86400)
    except REDIS_ERRORS as exc:
        logger.debug("Could not reserve the daily AI usage partition warning: %s", type(exc).__name__)
        return
    if first:
        count = await session.scalar(text("SELECT count(*) FROM ai_usage_entries_default"))
        logger.warning("The default AI usage partition still holds %d rows after partition maintenance", count)


def registry() -> list[SiblingGroup]:
    """Every sibling group whose months are managed: audit, AI usage, each conversation kind, the ingest batches."""
    return [AUDIT_LOG, AI_USAGE, *conversations.partition_groups(), conversations.ingest_batch_group()]


async def catch_up_group(session: AsyncSession, group: SiblingGroup, kinds_in_use: Collection[str]) -> list[str]:
    """Make what *group* lacks: the current month, and next month's where the health check asks for it.

    It does for the conversation kinds in use, and for the ingest batches when chats are. Another
    kind gets only its list levels and their defaults, as from the daily run, so that its first
    conversation can store passages.
    """
    level = group.tables[0].level
    if level is None:
        ahead = int(group.key == conversations.ingest_batch_group().key and conversations.KIND_CHAT in kinds_in_use)
        return await partitioning.catch_up(session, group, months_ahead=ahead, commit=True)
    if level.value in kinds_in_use:
        return await partitioning.catch_up(session, group, months_ahead=1, commit=True)
    if not await partitioning.missing(session, [name for t in group.tables for name in (t.parent, t.default)]):
        return []
    return await partitioning.ensure(session, group, [], commit=True)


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
    first = _add_months(today or _this_month(), 0)
    return await partitioning.ensure(session, AUDIT_LOG, [_add_months(first, n) for n in range(months_ahead + 1)])


@dataclass(frozen=True, slots=True)
class DroppedMonth:
    """A monthly audit table retention dropped: its name, its bounds and its rows by the planner's estimate."""

    name: str
    bounds: str | None
    rows_estimate: int | None


@dataclass(frozen=True, slots=True)
class RetentionFailure:
    """What retention could not do this run (a month it could not drop, the default partition's delete)."""

    target: str
    error: str
    sqlstate: str | None


@dataclass(slots=True)
class RetentionResult:
    """What one retention run did: the months dropped, the old rows deleted from the default partition, failures."""

    cutoff: date | None = None
    dropped: list[DroppedMonth] = field(default_factory=list)
    default_deleted: int = 0
    failures: list[RetentionFailure] = field(default_factory=list)
    skipped: bool = False

    @property
    def names(self) -> list[str]:
        """The names of the tables dropped."""
        return [month.name for month in self.dropped]


def failure_of(target: str, exc: BaseException) -> RetentionFailure:
    """*exc* as a retention failure: the error's class and SQLSTATE, never its text (it can quote values)."""
    original = getattr(exc, "orig", None)
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return RetentionFailure(target, type(original or exc).__name__, str(sqlstate) if sqlstate else None)


async def prune_partitions(
    engine: AsyncEngine,
    months: int,
    *,
    today: date | None = None,
) -> RetentionResult:
    """Drop audit data older than *months* whole months before the current one.

    The cutoff is the first day of the current month minus *months* months:
    with 12, everything before the same month a year ago goes. A monthly
    partition goes when its upper bound is at or before the cutoff, and so
    does a monthly table left detached (a run that stopped between detach and
    drop); rows older than the cutoff in the default partition are deleted.
    ``0`` keeps everything. Returns what was dropped, deleted and could not
    be done (the caller audits it: ``specivo.services.audit_retention``).

    Runs on a connection of its own in autocommit, so every statement is a
    transaction of its own and no lock outlives it. It holds the audit
    group's advisory lock, as :func:`ensure_partitions` does, so the two never
    take the parent's locks in opposite orders; while another run holds it,
    nothing is done. A partition is detached as :func:`_detach` says, then
    dropped (which locks the detached table only); one that stays busy is
    logged as an error and tried again by the next daily run.
    """
    if months <= 0:
        return RetentionResult()
    cutoff = _add_months(today or _this_month(), -months)
    result = RetentionResult(cutoff=cutoff)
    lock = {"namespace": ADVISORY_NAMESPACE, "key": AUDIT_LOG.key}
    async with engine.connect() as connection:
        conn = await connection.execution_options(isolation_level="AUTOCOMMIT")
        if not await conn.scalar(text("SELECT pg_try_advisory_lock(:namespace, hashtext(:key))"), lock):
            logger.info("Audit partitions: another run holds the lock; retention skipped")
            result.skipped = True
            return result
        await _set_lock_timeout(conn, DETACH_LOCK_TIMEOUT)
        try:
            for table in await _expired_tables(conn, cutoff):
                await _drop_one(conn, table, result)
            await _prune_default(conn, cutoff, result)
        finally:
            await conn.execute(text("RESET lock_timeout"))
            await conn.execute(text("SELECT pg_advisory_unlock(:namespace, hashtext(:key))"), lock)
    for month in result.dropped:
        logger.info("Dropped audit partition %s (retention %d months)", month.name, months)
    return result


@dataclass(frozen=True, slots=True)
class _MonthTable:
    """A monthly audit table past retention, and where it stands."""

    name: str
    attached: bool
    pending: bool
    bounds: str | None = None
    rows_estimate: int | None = None


async def _expired_tables(conn: AsyncConnection, cutoff: date) -> list[_MonthTable]:
    """The monthly audit tables that end at or before *cutoff*: partitions, and plain tables left detached."""
    rows = await conn.execute(
        text(
            "SELECT c.relname, i.inhrelid IS NOT NULL AS attached, coalesce(i.inhdetachpending, false) AS pending,"
            " pg_get_expr(c.relpartbound, c.oid) AS bounds,"
            " CASE WHEN c.reltuples >= 0 THEN c.reltuples::bigint END AS rows_estimate"
            " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_inherits i ON i.inhrelid = c.oid AND i.inhparent = to_regclass(:parent)"
            " WHERE n.nspname = current_schema() AND c.relkind = 'r' AND c.relname LIKE :prefix"
            " AND (i.inhrelid IS NOT NULL OR NOT c.relispartition)"
            " ORDER BY c.relname"
        ),
        {"parent": PARENT_TABLE, "prefix": f"{PARENT_TABLE}\\_%"},
    )
    expired: list[_MonthTable] = []
    for name, attached, pending, bounds, rows_estimate in rows:
        match = _MONTHLY_PARTITION.fullmatch(name)
        if match is not None and _add_months(date(int(match[1]), int(match[2]), 1), 1) <= cutoff:
            expired.append(
                _MonthTable(
                    str(name),
                    bool(attached),
                    bool(pending),
                    str(bounds) if bounds else None,
                    int(rows_estimate) if rows_estimate is not None else None,
                )
            )
    return expired


def _ident(name: str) -> str:
    """*name* as a quoted SQL identifier."""
    return '"' + name.replace('"', '""') + '"'


async def _detach(conn: AsyncConnection, table: _MonthTable) -> None:
    """Detach the partition *table* (*conn* is in autocommit).

    The default partition (which catches rows no month covers) rules out
    ``DETACH PARTITION ... CONCURRENTLY``, so a month is detached the plain
    way: its ``ACCESS EXCLUSIVE`` lock on the parent makes audit writes queue
    behind it while it waits, so the wait is bounded by
    :data:`DETACH_LOCK_TIMEOUT` and the lock is held for that one statement.

    A partition pending detach is not one this job leaves (it never detaches
    concurrently), but an operator's manual ``DETACH ... CONCURRENTLY`` that
    was cancelled does, and it blocks every later detach until finished:
    ``... FINALIZE`` completes it, waiting up to :data:`FINALIZE_LOCK_TIMEOUT`
    for the older transactions (its wait holds no writer up).
    """
    parent, name = _ident(PARENT_TABLE), _ident(table.name)
    if not table.pending:
        await conn.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {name}"))
        return
    logger.info("Finishing the interrupted detach of audit partition %s", table.name)
    await _set_lock_timeout(conn, FINALIZE_LOCK_TIMEOUT)
    try:
        await conn.execute(text(f"ALTER TABLE {parent} DETACH PARTITION {name} FINALIZE"))
    finally:
        await _set_lock_timeout(conn, DETACH_LOCK_TIMEOUT)


async def _set_lock_timeout(conn: AsyncConnection, value: str) -> None:
    await conn.execute(text("SELECT set_config('lock_timeout', :value, false)"), {"value": value})


async def _drop_one(conn: AsyncConnection, table: _MonthTable, result: RetentionResult) -> None:
    """Detach (when attached) and drop *table*; a table that stays busy is a failure, retried by the next run."""
    try:
        if table.attached:
            await _detach(conn, table)
        await conn.execute(text(f"DROP TABLE {_ident(table.name)}"))
    except DBAPIError as exc:
        logger.error("Could not drop audit partition %s, will retry tomorrow: %s", table.name, exc)
        result.failures.append(failure_of(table.name, exc))
        return
    result.dropped.append(DroppedMonth(table.name, table.bounds, table.rows_estimate))


async def _prune_default(conn: AsyncConnection, cutoff: date, result: RetentionResult) -> None:
    """Delete the rows older than *cutoff* (midnight UTC) from the default partition (*conn* is in autocommit)."""
    try:
        deleted = await conn.execute(
            text(f"DELETE FROM {_ident(DEFAULT_PARTITION)} WHERE created_at < :cutoff"),  # noqa: S608
            {"cutoff": datetime.combine(cutoff, time.min, tzinfo=UTC)},
        )
    except DBAPIError as exc:
        logger.error("Could not prune the default audit partition, will retry tomorrow: %s", exc)
        result.failures.append(failure_of(DEFAULT_PARTITION, exc))
        return
    result.default_deleted = getattr(deleted, "rowcount", 0) or 0
    if result.default_deleted:
        logger.info("Deleted %d audit rows older than %s from the default partition", result.default_deleted, cutoff)
