"""Month partitions of range-partitioned tables: created ahead, split out of the default partition, dropped.

A :class:`SiblingGroup` is a set of tables whose month partitions belong
together: the audit log is a group of one table; each conversation kind is a
group of the passage tables (``passages``, ``passage_revisions``, ...), whose
months are created, moved and dropped together. Each :class:`MonthTable` says
where its months hang (``parent``), the range column, its default partition,
the name and the bounds of a month, and, when the parent itself is a list
partition that may not exist yet, how to create it (:class:`ListLevel`).

Safe on a live database:

- **One run at a time per group.** Every unit of work first takes a
  transaction-level advisory lock for the group
  (``pg_try_advisory_xact_lock(namespace, key)``). A run that finds it held
  stops: another run is doing the work. :func:`drop_month` raises
  :class:`PartitionsBusyError` instead.
- **Short units.** Each step (a list level, a month of the group) runs in its
  own savepoint with ``SET LOCAL lock_timeout`` (the group's
  ``lock_timeout``); the caller's own setting is put back afterwards. With
  ``commit=True`` (the daily task) every step is its own transaction, so the
  locks of one month are released before the next one starts. A step that
  cannot get a lock in time is rolled back, logged and tried again by the
  next run; the other steps go on.
- **Locks first, in the application's order.** An attach or detach locks
  more than its parent: the default partition (``ACCESS EXCLUSIVE``, it is
  scanned), the tables its foreign keys point at and the tables that point at
  it (``SHARE ROW EXCLUSIVE``). A step takes the group's ``locks_first``
  tables (the containers the application writes before the partitioned
  tables) and then the partitioned tables in a fixed order up front, so
  it waits once, and never holds a lock a writer needs while waiting for one
  that writer holds.
- **Create, then attach.** A month is created standalone
  (``CREATE TABLE ... (LIKE parent INCLUDING DEFAULTS INCLUDING CONSTRAINTS)``)
  and attached with ``ATTACH PARTITION``, which takes ``SHARE UPDATE
  EXCLUSIVE`` on the parent (not ``ACCESS EXCLUSIVE`` as ``CREATE TABLE ...
  PARTITION OF`` does). Indexes, keys, identity and foreign keys of the parent
  are added by the attach.
- **Rows waiting in the default partition** for a month are moved into the
  new table before the attach (PostgreSQL refuses a partition whose range the
  default partition still holds rows of). The defaults are locked against
  inserts (``EXCLUSIVE``) and the tables pointing into the group against
  writes first. A check then makes sure no row *outside* the moved set points
  at a moved row (``ON DELETE CASCADE`` would delete it); if one does, the
  month stays in the default partition and a warning is logged
  (:class:`PartitionBlockedError`). The rows are moved with the tables that
  point at others first, and attached with the referenced tables first.
- **Idempotent.** A month or a level that exists is skipped; a second run
  changes nothing.

Names and bounds come from the registry (constants and computed dates or
UUIDs), never from input; :func:`_checked` refuses anything else before it is
put into SQL.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace

logger = logging.getLogger(__name__)

#: How long a partition change waits for a lock before it gives up (the next run tries again).
LOCK_TIMEOUT = "5s"
#: The first key of the group advisory locks (``pg_try_advisory_xact_lock(namespace, hashtext(group))``).
ADVISORY_NAMESPACE = int(LockNamespace.TABLE_PARTITIONS)

_NAME = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")
_LITERAL = re.compile(r"^[0-9a-fA-F:.\- T+]+$")
_TIMEOUT = re.compile(r"^\d+(ms|s)$")


class PartitionsBusyError(RuntimeError):
    """Another run holds the group's advisory lock."""


class PartitionBlockedError(RuntimeError):
    """Moving or dropping a month would cascade into rows of another month that point into it."""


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

    @property
    def root(self) -> str:
        """The top of the table's partition tree."""
        return self.level.root if self.level else self.parent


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
    #: Referenced tables before the tables that point at them (the order writers use).
    tables: tuple[MonthTable, ...]
    references: tuple[Reference, ...] = ()
    #: SQL giving the first day of the UTC month of ``{key}``; with it, every month that has rows in a
    #: default partition is split out, not only the months asked for. None: only those.
    month_of_key: str | None = None
    #: Tables every step locks first (``SHARE ROW EXCLUSIVE``), in the order the application writes
    #: them: the ones the group's foreign keys point at, which an attach or detach locks anyway.
    locks_first: tuple[str, ...] = ()
    lock_timeout: str = LOCK_TIMEOUT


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
            text("SELECT pg_try_advisory_xact_lock(:namespace, hashtext(:key))"),
            {"namespace": ADVISORY_NAMESPACE, "key": group.key},
        )
    )


@asynccontextmanager
async def _step(session: AsyncSession, group: SiblingGroup) -> AsyncIterator[None]:
    """A savepoint with the group's ``lock_timeout``; the caller's setting is put back afterwards."""
    previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
    try:
        async with session.begin_nested():
            await session.execute(text(f"SET LOCAL lock_timeout = '{_checked(group.lock_timeout, _TIMEOUT)}'"))
            yield
    finally:
        await session.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})


async def _lock(session: AsyncSession, names: Iterable[str], mode: str) -> None:
    """``LOCK TABLE`` each of *names* that exists, one after another in the order given."""
    for name in names:
        if await exists(session, name):
            await session.execute(text(f"LOCK TABLE {_checked(name)} IN {mode} MODE"))


async def _next_unit(session: AsyncSession, group: SiblingGroup, *, commit: bool) -> bool:
    """With *commit*, end this transaction and take the group's lock in the next; False when another run has it."""
    if not commit:
        return True
    await session.commit()
    if await _locked(session, group):
        return True
    logger.info("Partitions of %s: another run took over, stopped", group.key)
    return False


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


async def ensure(
    session: AsyncSession, group: SiblingGroup, months: Iterable[date], *, commit: bool = False
) -> list[str]:
    """Create the group's list levels, and the partitions of *months* and of every month waiting in a default.

    Returns the names created, in order (a list level, then its default). A step that fails (a lock it could
    not get, an overlapping table) is logged and skipped; the next run tries
    again. Nothing is done while another run holds the group's lock. With
    *commit* each step is committed on its own (the session must not hold
    other work); else the caller commits.
    """
    if not await _locked(session, group):
        logger.info("Partitions of %s: another run is at work, skipped", group.key)
        return []
    created: list[str] = []
    if not await _ensure_levels(session, group, created, commit=commit):
        return created
    async with _step(session, group):
        waiting = await _waiting_months(session, group)
    for month in sorted(set(months) | waiting):
        created += await _ensure_month(session, group, month)
        if not await _next_unit(session, group, commit=commit):
            break
    return created


async def _ensure_levels(session: AsyncSession, group: SiblingGroup, created: list[str], *, commit: bool) -> bool:
    """Create the list partitions the months hang on, where missing (added to *created*); False when one failed."""
    for table in group.tables:
        if table.level is None or await exists(session, table.parent):
            continue
        root, parent, key = _checked(table.level.root), _checked(table.parent), _checked(table.key)
        try:
            async with _step(session, group):
                await _lock(session, group.locks_first, "SHARE ROW EXCLUSIVE")
                await session.execute(
                    text(
                        f"CREATE TABLE {parent} (LIKE {root} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
                        f" PARTITION BY RANGE ({key})"
                    )
                )
                await session.execute(
                    text(
                        f"ALTER TABLE {root} ATTACH PARTITION {parent} FOR VALUES IN ('{_checked(table.level.value)}')"
                    ),
                )
                # After the attach, so the default takes the identity and keys the attach gave the level.
                await session.execute(text(f"CREATE TABLE {_checked(table.default)} PARTITION OF {parent} DEFAULT"))
        except Exception as exc:  # the next run tries again  # noqa: BLE001
            logger.warning("Could not create partition %s: %s", parent, exc)
            return False
        logger.info("Created partition %s with its default partition", parent)
        created += [parent, table.default]
        if not await _next_unit(session, group, commit=commit):
            return False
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
    """Create the group's missing partitions of *month* in one step; the names created."""
    absent = [table for table in group.tables if not await exists(session, table.name(month))]
    if not absent:
        return []
    names = [table.name(month) for table in absent]
    try:
        async with _step(session, group):
            moved = await _create_month(session, group, absent, month)
    except PartitionBlockedError as blocked:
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


def _children_of(group: SiblingGroup, tables: list[MonthTable]) -> list[str]:
    """The parents of the tables that point at any of *tables*, in group order."""
    pointing = {ref.child for ref in group.references if group.tables[ref.parent] in tables}
    return [group.tables[i].parent for i in sorted(pointing)]


async def _create_month(
    session: AsyncSession, group: SiblingGroup, absent: list[MonthTable], month: date
) -> dict[str, int]:
    """Create *absent* months standalone, move their waiting rows in, attach them; rows moved per name."""
    await _lock(session, group.locks_first, "SHARE ROW EXCLUSIVE")
    await _lock(session, [table.default for table in absent], "EXCLUSIVE")  # no inserts until the attach
    waiting = [table for table in absent if await _has_waiting_rows(session, table, month)]
    if waiting:
        await _lock(session, _children_of(group, waiting), "SHARE ROW EXCLUSIVE")  # nothing new points in
        await _check_split_references(session, group, waiting, month)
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
        columns = await _columns(session, table.parent)
        result = await session.execute(
            text(
                f"WITH moved AS (DELETE FROM {_checked(table.default)} WHERE {_range(table, month)}"  # noqa: S608
                f" RETURNING {columns}) INSERT INTO {name} ({columns}) SELECT {columns} FROM moved"
            )
        )
        moved[name] = int(getattr(result, "rowcount", 0) or 0)
    for table in absent:  # referenced tables first: the attach of a referencing one checks its keys
        await session.execute(
            text(
                f"ALTER TABLE {_checked(table.parent)} ATTACH PARTITION {_checked(table.name(month))}"
                f" {_for_values(table, month)}"
            )
        )
    return moved


async def _columns(session: AsyncSession, table: str) -> str:
    """The stored columns of *table*, quoted and comma-separated, in their order."""
    return str(
        await session.scalar(
            text(
                "SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) FROM pg_attribute"
                " WHERE attrelid = to_regclass(:table) AND attnum > 0 AND NOT attisdropped AND attgenerated = ''"
            ),
            {"table": table},
        )
    )


async def _has_waiting_rows(session: AsyncSession, table: MonthTable, month: date) -> bool:
    if not await exists(session, table.default):
        return False
    return bool(
        await session.scalar(
            text(f"SELECT EXISTS (SELECT 1 FROM {_checked(table.default)} WHERE {_range(table, month)})")  # noqa: S608
        )
    )


def _join_on(ref: Reference) -> str:
    return " AND ".join(
        f"c.{_checked(c)} = p.{_checked(p)}" for c, p in zip(ref.child_columns, ref.parent_columns, strict=True)
    )


async def _check_split_references(
    session: AsyncSession, group: SiblingGroup, waiting: list[MonthTable], month: date
) -> None:
    """Raise :class:`PartitionBlockedError` when a row that is not moved points at a row that is."""
    for ref in group.references:
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if parent not in waiting:
            continue
        found = await session.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {_checked(child.parent)} c"  # noqa: S608
                f" JOIN {_checked(parent.default)} p ON {_join_on(ref)} WHERE {_range(parent, month, 'p')}"
                f" AND NOT (c.tableoid = to_regclass(:child_default) AND {_range(child, month, 'c')}))"
            ),
            {"child_default": child.default},
        )
        if found:
            raise PartitionBlockedError(f"rows of {child.parent} outside the month point at rows of {parent.default}")


# ---------------------------------------------------------------------------
# Drop
# ---------------------------------------------------------------------------


async def drop_month(session: AsyncSession, group: SiblingGroup, month: date, *, today: date) -> list[str]:
    """Drop *month* of every table of *group* together; the partitions dropped.

    Refuses (``ValueError``) a month that is not wholly before *today*'s
    month. Raises :class:`PartitionsBusyError` while another run holds the
    group's lock, and :class:`PartitionBlockedError` when a row of another
    month points at a row of this one (dropping would cascade into it). In
    one step: the ``locks_first`` tables, then the group's tables are locked
    up front (``ACCESS EXCLUSIVE``; for a table with foreign keys inside the
    group the whole tree from its root, which its detach and drop need, so
    every kind's rows of those tables wait until the caller commits: commit
    at once, and run it off-peak). Then, the tables that point at others first, each month
    partition is detached and dropped, and rows of the month still in a
    default partition are deleted. On any error nothing of the month is
    dropped and the error is raised. The caller commits.
    """
    first = month.replace(day=1)
    if first >= today.replace(day=1):
        raise ValueError(f"{first:%Y-%m} is not wholly in the past")
    if not await _locked(session, group):
        raise PartitionsBusyError(group.key)
    dropped: list[str] = []
    async with _step(session, group):
        await _lock(session, group.locks_first, "SHARE ROW EXCLUSIVE")
        await _lock(session, _drop_locks(group), "ACCESS EXCLUSIVE")
        await _check_drop_references(session, group, first)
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


def _drop_locks(group: SiblingGroup) -> list[str]:
    """What a drop locks: the root of a table with keys in the group (its detach locks the tree), else its parent."""
    keyed = {i for ref in group.references for i in (ref.child, ref.parent)}
    return list(dict.fromkeys(t.root if i in keyed else t.parent for i, t in enumerate(group.tables)))


async def _check_drop_references(session: AsyncSession, group: SiblingGroup, month: date) -> None:
    """Raise :class:`PartitionBlockedError` when a row of another month points at a row of *month*."""
    for ref in group.references:
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if not (await exists(session, parent.parent) and await exists(session, child.parent)):
            continue
        found = await session.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {_checked(child.parent)} c"  # noqa: S608
                f" JOIN {_checked(parent.parent)} p ON {_join_on(ref)} WHERE {_range(parent, month, 'p')}"
                f" AND NOT ({_range(child, month, 'c')}))"
            )
        )
        if found:
            raise PartitionBlockedError(
                f"rows of {child.parent} of another month point at rows of {parent.parent} in {month:%Y-%m}"
            )
