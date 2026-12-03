"""Month partitions of range-partitioned tables: created ahead, split out of the default partition, dropped.

A :class:`SiblingGroup` is a set of tables whose month partitions belong
together: the audit log is a group of one table; each conversation kind is a
group of the passage tables (``passages``, ``passage_revisions``, ...), whose
months are created, moved and dropped together. Each :class:`MonthTable` says
where its months hang (``parent``), the range column, its default partition,
the name and the bounds of a month, and, when the parent itself is a list
partition that may not exist yet, how to create it (:class:`ListLevel`).

Safe on a live database:

- **One run at a time per group.** Every operation first takes a
  transaction-level advisory lock for the group
  (``pg_try_advisory_xact_lock``). A second run that finds it held does
  nothing: the first one is doing the work. :func:`drop_month` raises
  :class:`PartitionsBusyError` instead.
- **Each step in its own savepoint** with ``SET LOCAL lock_timeout``
  (:data:`LOCK_TIMEOUT`): a step that cannot get its lock in time is rolled
  back, logged and tried again by the next run; the other steps go on.
- **Create, then attach.** A month is created standalone
  (``CREATE TABLE ... (LIKE parent INCLUDING DEFAULTS INCLUDING CONSTRAINTS)``)
  and attached with ``ATTACH PARTITION``, which takes only a ``SHARE UPDATE
  EXCLUSIVE`` lock on the parent, so reads and writes of the other months go
  on. Indexes, keys and foreign keys of the parent are added by the attach.
- **Rows waiting in the default partition** for a month are moved into the
  new table before the attach (PostgreSQL refuses a partition whose range the
  default partition still holds rows of). In a group, the tables are created
  first, the rows are moved with the tables that point at others first, and
  the attach runs with the referenced tables first, all in the month's one
  savepoint. Before moving, a check makes sure no row *outside* the moved
  set points at a moved row (``ON DELETE CASCADE`` would delete it): if one
  does, the month is left in the default partition and a warning is logged.
- **Idempotent.** A month or a level that exists is skipped; a second run
  changes nothing.

Names and bounds come from the registry (constants and computed dates or
UUIDs), never from input; :func:`_checked` refuses anything else before it is
put into SQL.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: How long a partition change waits for a lock before it gives up (the next run tries again).
LOCK_TIMEOUT = "5s"

_NAME = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")
_LITERAL = re.compile(r"^[0-9a-fA-F:.\- T+]+$")


class PartitionsBusyError(RuntimeError):
    """Another run holds the group's advisory lock."""


@dataclass(frozen=True, slots=True)
class ListLevel:
    """The parent of a table's months is the list partition of *root* for *value*, created when missing."""

    root: str
    value: str


@dataclass(frozen=True, slots=True)
class MonthTable:
    """One table split into month partitions under *parent* by the range column *key*."""

    #: The table the months attach to (qualified when not in ``public``).
    parent: str
    key: str
    #: The default partition of *parent*.
    default: str
    #: The month partition's name (qualified like *parent*).
    name: Callable[[date], str]
    #: The month's ``FROM`` and ``TO`` values, as SQL literals without quotes.
    bounds: Callable[[date], tuple[str, str]]
    #: How to create *parent* when it does not exist yet; None: it always exists.
    level: ListLevel | None = None


@dataclass(frozen=True, slots=True)
class Reference:
    """A foreign key inside a group: rows of ``tables[child]`` point at rows of ``tables[parent]``."""

    child: int
    child_columns: tuple[str, ...]
    parent: int
    parent_columns: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SiblingGroup:
    """Tables whose month partitions are created, moved and dropped together."""

    #: The name of the advisory lock and of the logs.
    key: str
    #: Referenced tables before the tables that point at them.
    tables: tuple[MonthTable, ...]
    references: tuple[Reference, ...] = ()
    #: SQL giving the first day of the month of ``{key}``; with it, every month that has rows in a
    #: default partition is split out, not only the months asked for. None: only those.
    month_of_key: str | None = None


def _checked(value: str, pattern: re.Pattern[str] = _NAME) -> str:
    if not pattern.match(value):
        raise ValueError(f"refusing a partition name or bound that is not plain: {value!r}")
    return value


def _range(table: MonthTable, month: date, alias: str = "") -> str:
    """``key >= lower AND key < upper`` for *month*, with literals (read like the partition bounds)."""
    lower, upper = (_checked(b, _LITERAL) for b in table.bounds(month))
    key = f"{alias}.{_checked(table.key)}" if alias else _checked(table.key)
    return f"{key} >= '{lower}' AND {key} < '{upper}'"


def _for_values(table: MonthTable, month: date) -> str:
    lower, upper = (_checked(b, _LITERAL) for b in table.bounds(month))
    return f"FOR VALUES FROM ('{lower}') TO ('{upper}')"


async def exists(session: AsyncSession, name: str) -> bool:
    """Whether the table *name* exists."""
    return bool(await session.scalar(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": name}))


async def missing(session: AsyncSession, names: Iterable[str]) -> list[str]:
    """The tables of *names* that do not exist, in the order given."""
    wanted = list(names)
    if not wanted:
        return []
    absent = set(
        (
            await session.scalars(
                text("SELECT n FROM unnest(CAST(:names AS text[])) AS n WHERE to_regclass(n) IS NULL"),
                {"names": wanted},
            )
        ).all()
    )
    return [name for name in wanted if name in absent]


async def _locked(session: AsyncSession, group: SiblingGroup) -> bool:
    return bool(
        await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": f"specivo:partitions:{group.key}"}
        )
    )


async def _lock_timeout(session: AsyncSession) -> None:
    await session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


async def ensure(session: AsyncSession, group: SiblingGroup, months: Iterable[date]) -> list[str]:
    """Create the partitions of *months* (and of every month waiting in a default partition) for every table.

    Returns the names created, in order. A step that fails (a lock it could
    not get, an overlapping table) is logged and skipped; the next run tries
    again. Nothing is done while another run holds the group's lock. The
    caller commits.
    """
    if not await _locked(session, group):
        logger.info("Partitions of %s: another run is at work, skipped", group.key)
        return []
    if not await _ensure_levels(session, group):
        return []
    created: list[str] = []
    for month in sorted(set(months) | await _waiting_months(session, group)):
        created += await _ensure_month(session, group, month)
    return created


async def _ensure_levels(session: AsyncSession, group: SiblingGroup) -> bool:
    """Create the list partitions the months hang on, where missing; False when one could not be."""
    for table in group.tables:
        if table.level is None or await exists(session, table.parent):
            continue
        root, parent, key = _checked(table.level.root), _checked(table.parent), _checked(table.key)
        try:
            async with session.begin_nested():
                await _lock_timeout(session)
                await session.execute(
                    text(
                        f"CREATE TABLE {parent} (LIKE {root} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
                        f" PARTITION BY RANGE ({key})"
                    )
                )
                await session.execute(text(f"CREATE TABLE {_checked(table.default)} PARTITION OF {parent} DEFAULT"))
                await session.execute(
                    text(
                        f"ALTER TABLE {root} ATTACH PARTITION {parent} FOR VALUES IN ('{_checked(table.level.value)}')"
                    )
                )
        except Exception as exc:  # the next run tries again  # noqa: BLE001
            logger.warning("Could not create partition %s: %s", parent, exc)
            return False
        logger.info("Created partition %s with its default partition", parent)
    return True


async def _waiting_months(session: AsyncSession, group: SiblingGroup) -> set[date]:
    """The months that have rows in a default partition of the group (only with ``month_of_key``)."""
    if group.month_of_key is None:
        return set()
    months: set[date] = set()
    for table in group.tables:
        if not await exists(session, table.default):
            continue
        month = group.month_of_key.format(key=_checked(table.key))
        rows = await session.scalars(
            text(f"SELECT DISTINCT {month} FROM {_checked(table.default)} WHERE {month} IS NOT NULL")  # noqa: S608
        )
        months.update(rows.all())
    return months


async def _ensure_month(session: AsyncSession, group: SiblingGroup, month: date) -> list[str]:
    """Create the group's missing partitions of *month* in one savepoint; the names created."""
    absent = [table for table in group.tables if not await exists(session, table.name(month))]
    if not absent:
        return []
    names = [table.name(month) for table in absent]
    try:
        async with session.begin_nested():
            await _lock_timeout(session)
            moved = await _create_month(session, group, absent, month)
    except _BlockedError as blocked:
        logger.warning("Left %s in the default partition: %s", ", ".join(names), blocked)
        return []
    except Exception as exc:  # one month must not stop the others  # noqa: BLE001
        logger.warning("Could not create partition %s: %s", ", ".join(names), exc)
        return []
    for name in names:
        if moved.get(name):
            logger.info("Created partition %s and moved %d rows into it from the default partition", name, moved[name])
        else:
            logger.info("Created partition %s", name)
    return names


class _BlockedError(Exception):
    """Moving a month out of the default partition would cascade into rows that are not moved."""


async def _create_month(
    session: AsyncSession, group: SiblingGroup, absent: list[MonthTable], month: date
) -> dict[str, int]:
    """Create *absent* months standalone, move their waiting rows in, attach them; rows moved per name."""
    waiting = [table for table in absent if await _has_waiting_rows(session, table, month)]
    if waiting:
        await _check_references(session, group, waiting, month)
    for table in absent:
        await session.execute(
            text(
                f"CREATE TABLE {_checked(table.name(month))}"
                f" (LIKE {_checked(table.parent)} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
            )
        )
    moved: dict[str, int] = {}
    for table in reversed(waiting):  # rows that point at others leave first: nothing cascades into them
        name = table.name(month)
        result = await session.execute(
            text(
                f"WITH moved AS (DELETE FROM {_checked(table.default)} WHERE {_range(table, month)} RETURNING *) "  # noqa: S608
                f"INSERT INTO {name} SELECT * FROM moved"
            )
        )
        moved[name] = int(getattr(result, "rowcount", 0) or 0)
    for table in absent:  # referenced tables first: the attach of a referencing one checks its keys
        await session.execute(
            text(f"ALTER TABLE {table.parent} ATTACH PARTITION {table.name(month)} {_for_values(table, month)}")
        )
    return moved


async def _has_waiting_rows(session: AsyncSession, table: MonthTable, month: date) -> bool:
    if not await exists(session, table.default):
        return False
    return bool(
        await session.scalar(
            text(f"SELECT EXISTS (SELECT 1 FROM {_checked(table.default)} WHERE {_range(table, month)})")  # noqa: S608
        )
    )


async def _check_references(session: AsyncSession, group: SiblingGroup, waiting: list[MonthTable], month: date) -> None:
    """Raise :class:`_BlockedError` when a row that is not moved points at a row that is."""
    for ref in group.references:
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if parent not in waiting:
            continue
        on = " AND ".join(
            f"c.{_checked(c)} = p.{_checked(p)}" for c, p in zip(ref.child_columns, ref.parent_columns, strict=True)
        )
        found = await session.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {_checked(child.parent)} c JOIN {_checked(parent.default)} p ON {on}"  # noqa: S608
                f" WHERE {_range(parent, month, 'p')}"
                f" AND NOT (c.tableoid = to_regclass(:child_default) AND {_range(child, month, 'c')}))"
            ),
            {"child_default": child.default},
        )
        if found:
            raise _BlockedError(f"rows of {child.parent} outside the month point at rows of {parent.default} in it")


# ---------------------------------------------------------------------------
# Drop
# ---------------------------------------------------------------------------


async def drop_month(session: AsyncSession, group: SiblingGroup, month: date, *, today: date) -> list[str]:
    """Drop *month* of every table of *group* together; the partitions dropped.

    Refuses (``ValueError``) a month that is not wholly before *today*'s
    month. Raises :class:`PartitionsBusyError` while another run holds the group's
    lock. In one savepoint with ``lock_timeout``, the tables that point at
    others first: each month partition is detached and dropped, and rows of
    the month still waiting in a default partition are deleted. On any error
    nothing of the month is dropped and the error is raised. The caller
    commits.
    """
    first = month.replace(day=1)
    if first >= today.replace(day=1):
        raise ValueError(f"{first:%Y-%m} is not wholly in the past")
    if not await _locked(session, group):
        raise PartitionsBusyError(group.key)
    dropped: list[str] = []
    async with session.begin_nested():
        await _lock_timeout(session)
        for table in reversed(group.tables):
            name = _checked(table.name(first))
            if await exists(session, name):
                await session.execute(text(f"ALTER TABLE {_checked(table.parent)} DETACH PARTITION {name}"))
                await session.execute(text(f"DROP TABLE {name}"))
                dropped.append(name)
            elif await exists(session, table.default):
                await session.execute(
                    text(f"DELETE FROM {_checked(table.default)} WHERE {_range(table, first)}")  # noqa: S608
                )
    for name in dropped:
        logger.info("Dropped partition %s", name)
    return dropped
