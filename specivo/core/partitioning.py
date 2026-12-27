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
  stops: another run is doing the work. :func:`~specivo.core.partition_retention.drop_month` raises
  :class:`PartitionsBusyError` instead.
- **Short units.** Each step (a list level, a month of the group) runs in its
  own savepoint with ``SET LOCAL lock_timeout`` (the group's
  ``lock_timeout``); the caller's own setting is put back afterwards. With
  ``commit=True`` (the daily task) every step is its own transaction, so the
  locks of one month are released before the next one starts. A step that
  cannot get a lock in time is rolled back, logged and tried again by the
  next run; the other steps go on.
- **Locks first, in the application's order.** An attach or detach locks
  more than its parent: the default partition, the tables its foreign keys
  point at and the tables that point at it (``SHARE ROW EXCLUSIVE``). A
  step takes the group's ``locks_first`` tables (the containers the
  application writes before the partitioned tables), the roots its foreign
  keys point at, and then the partitioned tables in a fixed order up front,
  so it waits once. That
  only orders writers too if they take a *table* lock that conflicts with
  ``SHARE ROW EXCLUSIVE`` on the ``locks_first`` table before they touch a
  partitioned one: a ``SELECT ... FOR UPDATE`` alone is ``ROW SHARE``,
  which does not. So the conversation writers' lock
  (``conversation_service.lock``) runs ``LOCK TABLE conv.conversations IN
  ROW EXCLUSIVE MODE`` before its row lock: a writer either holds it (the
  step waits for the writer, at most its ``lock_timeout``) or waits for the
  step before it takes any passage lock. Neither holds a lock the other
  needs while waiting.
- **Create, then attach, without scanning the default under its exclusive
  lock.** A month is created standalone (``CREATE TABLE ... (LIKE parent
  INCLUDING DEFAULTS INCLUDING CONSTRAINTS)``) and attached with ``ATTACH
  PARTITION``, which takes ``SHARE UPDATE EXCLUSIVE`` on the parent but
  ``ACCESS EXCLUSIVE`` on the default partition, which it would scan to prove
  that no row of the month is there. A valid ``CHECK (NOT (key in the
  month))`` on the default (named ``ck_attach_YYYY_MM``, a prefix reserved
  for this) proves it instead, so the attach skips its scan; the constraint
  is dropped right after. Two ways to get it:

  - **A month that has not begun and has no rows waiting** (the usual case:
    the daily task creates months ahead): step 1, in a transaction of its
    own, adds the ``CHECK ... NOT VALID`` (an instant ``ACCESS EXCLUSIVE``,
    no scan); step 2 runs ``VALIDATE CONSTRAINT`` (a scan under ``SHARE
    UPDATE EXCLUSIVE``: reads and writes go on), attaches and drops it.
    Between the steps a write of that future month into the default would
    fail; none is expected. A run that fails drops the constraint (a few
    tries), the next run drops what a stopped run left, and a periodic task
    (:func:`drop_leftover_exclusions`) drops any left in between.
  - **A month that has begun, or has rows waiting in a default** (a stalled
    task, a message from years ago): one step with its tables' writers
    waiting (``EXCLUSIVE`` on the parents and defaults: reads go on). Rows
    waiting leave through a holding table: a check makes sure no row
    *outside* the moved set points at a moved row (``ON DELETE CASCADE``
    would delete it), otherwise the month stays in the default with a
    warning (:class:`PartitionBlockedError`; ``partition_retention.blocked_months``
    reports it). The rows move into temporary tables (the tables that point
    at others first), the ``CHECK`` is added and validated under the lock,
    the empty month is attached, and the rows are inserted again through the
    parent (referenced tables first). Writers wait, none fails; readers see
    the rows in the default until the step commits.

  Errors are logged by class and SQLSTATE only: a violation's DETAIL can
  repeat a row's text.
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
from datetime import UTC, date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace
from specivo.core.lock_timeout import local_lock_timeout

logger = logging.getLogger(__name__)

#: How long a partition change waits for a lock before it gives up (the next run tries again).
LOCK_TIMEOUT = "5s"
#: The first key of the group advisory locks (``pg_try_advisory_xact_lock(namespace, hashtext(group))``).
ADVISORY_NAMESPACE = int(LockNamespace.TABLE_PARTITIONS)

_NAME = re.compile(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)?$")
_LITERAL = re.compile(r"^[0-9a-fA-F:.\- T+]+$")
_TIMEOUT = re.compile(r"^\d+(ms|s)$")
_PARTITION_BOUNDS = re.compile(r"FROM \('([^']*)'\) TO \('([^']*)'\)")
#: The name of the ``CHECK`` a month's attach puts on a default partition (:func:`exclusion_name`).
_EXCLUSION_PREFIX = "ck_attach_"
#: How often a failed drop of the exclusions is tried again at once (the periodic clean-up does the rest).
_DROP_ATTEMPTS = 3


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
    #: A new month starts where the month before it ends, and ends where the month after it starts, when
    #: those partitions exist: months created before the bounds were written another way stay as they are.
    adjoins: bool = False
    #: Moving existing rows must bypass parent statement triggers for this table.
    reinsert_into_child: bool = False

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


def _between(table: MonthTable, bounds: tuple[str, str], alias: str = "") -> str:
    """``key >= lower AND key < upper`` with literals (read like the partition bounds)."""
    lower, upper = (_checked(b, _LITERAL) for b in bounds)
    key = f"{alias}.{_checked(table.key)}" if alias else _checked(table.key)
    return f"{key} >= '{lower}' AND {key} < '{upper}'"


def _range(table: MonthTable, month: date, alias: str = "") -> str:
    """:func:`_between` with the registry's bounds of *month*."""
    return _between(table, table.bounds(month), alias)


def _add_months(month: date, count: int) -> date:
    """The first day of the month *count* months after *month* (before it, for a negative count)."""
    index = month.year * 12 + month.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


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
    async with session.begin_nested(), local_lock_timeout(session, _checked(group.lock_timeout, _TIMEOUT)):
        yield


async def _lock(session: AsyncSession, names: Iterable[str], mode: str) -> None:
    """``LOCK TABLE`` each of *names* that exists, one after another in the order given."""
    for name in names:
        if await exists(session, name):
            await session.execute(text(f"LOCK TABLE {_checked(name)} IN {mode} MODE"))


async def _lock_ahead(session: AsyncSession, group: SiblingGroup) -> None:
    """What every attach locks sooner or later, taken before any partitioned table: see "Locks first" above.

    The attach of a table with a foreign key into the group locks the root of
    the table it points at. Taken only then, a write that holds the root and
    waits for the locked month would be a deadlock.
    """
    await _lock(session, group.locks_first, "SHARE ROW EXCLUSIVE")
    for root in dict.fromkeys(group.tables[i].root for i in sorted({ref.parent for ref in group.references})):
        if await exists(session, root):
            await session.execute(text(f"LOCK TABLE ONLY {_checked(root)} IN SHARE ROW EXCLUSIVE MODE"))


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
    await _drop_exclusions(session, group, await _leftover_exclusions(session, group))
    async with _step(session, group):
        waiting = await _waiting_months(session, group)
    for month in sorted(set(months) | waiting):
        created += await _ensure_month(session, group, month, commit=commit)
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
                await _lock_ahead(session, group)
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
        except Exception as exc:  # noqa: BLE001 - the next run tries again
            logger.warning("Could not create partition %s: %s", parent, _db_error(exc))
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


@dataclass(frozen=True, slots=True)
class _Plan:
    """The tables of one month to create, the bounds each gets (SQL literals), and those with rows waiting."""

    month: date
    tables: tuple[MonthTable, ...]
    bounds: tuple[tuple[str, str], ...]
    waiting: tuple[MonthTable, ...] = ()

    def of(self, table: MonthTable) -> tuple[str, str]:
        """The bounds of *table*'s month: the planned ones, or the registry's for a table not created now."""
        return self.bounds[self.tables.index(table)] if table in self.tables else table.bounds(self.month)

    def exclusions(self) -> list[tuple[str, str]]:
        """``(default partition, constraint)`` of each planned table."""
        return [(table.default, exclusion_name(self.month)) for table in self.tables]

    @property
    def under_lock(self) -> bool:
        """Whether the month is attached in one step with its tables' writers waiting (see :func:`_attach_locked`).

        A month with rows waiting in a default, and a month that has begun
        (rows of it may be written any time), never get the two-step
        exclusion: between the steps a write of the month would fail.
        """
        return bool(self.waiting) or self.month <= _current_month()


def _current_month() -> date:
    return datetime.now(UTC).date().replace(day=1)


def exclusion_name(month: date) -> str:
    """The ``CHECK`` that keeps *month* out of a default partition while the month is attached."""
    return f"{_EXCLUSION_PREFIX}{month.year:04d}_{month.month:02d}"


async def _ensure_month(session: AsyncSession, group: SiblingGroup, month: date, *, commit: bool) -> list[str]:
    """Create the group's missing partitions of *month* (see :func:`_attach_locked`, :func:`_attach_checked`)."""
    absent = [table for table in group.tables if not await exists(session, table.name(month))]
    if not absent:
        return []
    names = [table.name(month) for table in absent]
    plans: list[_Plan] = []
    moved: dict[str, int] | None = None
    try:
        moved = await _attach(session, group, absent, month, plans, commit=commit)
    except PartitionBlockedError as blocked:
        logger.warning("Left %s in the default partition: %s", ", ".join(names), blocked)
    except Exception as exc:  # noqa: BLE001 - one month must not stop the others
        logger.warning("Could not create partition %s: %s", ", ".join(names), _db_error(exc))
    if moved is None:
        await _drop_exclusions(session, group, plans[0].exclusions() if plans else [])
        return []
    _log_created(names, moved)
    return names


def _db_error(exc: BaseException) -> str:
    """What to log of a failed step: the error class and SQLSTATE, never a DETAIL (it can repeat a row's text)."""
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None) or getattr(exc, "sqlstate", None) or getattr(exc, "code", None)
    return f"{type(orig or exc).__name__}" + (f" (SQLSTATE {state})" if state else "")


def _log_created(names: list[str], moved: dict[str, int]) -> None:
    for name in names:
        if moved.get(name):
            logger.info("Created partition %s and moved %d rows into it from the default partition", name, moved[name])
        else:
            logger.info("Created partition %s", name)


async def _attach(
    session: AsyncSession,
    group: SiblingGroup,
    absent: list[MonthTable],
    month: date,
    plans: list[_Plan],
    *,
    commit: bool,
) -> dict[str, int] | None:
    """Plan the month, then attach it in one locked step or in two; None when the run lost its lock."""
    async with _step(session, group):
        plan = await _plan(session, group, absent, month)
        if plan.under_lock:
            return await _attach_locked(session, group, plan)
        plans.append(plan)
        await _add_exclusions(session, plan)
    if not await _next_unit(session, group, commit=commit):
        plans.clear()  # left to the run that took over, or to the periodic clean-up (drop_leftover_exclusions)
        return None
    async with _step(session, group):
        return await _attach_checked(session, group, plan)


async def _plan(session: AsyncSession, group: SiblingGroup, absent: list[MonthTable], month: date) -> _Plan:
    """The bounds of *absent* and the tables with rows waiting; :class:`PartitionBlockedError` for a blocked month."""
    plan = _Plan(month, tuple(absent), tuple([await _bounds(session, table, month) for table in absent]))
    waiting = tuple([table for table in absent if await _has_waiting_rows(session, table, plan.of(table))])
    if waiting:
        await _check_split_references(session, group, list(waiting), plan)  # read only: nothing changed yet
    return _Plan(plan.month, plan.tables, plan.bounds, waiting)


async def _bounds(session: AsyncSession, table: MonthTable, month: date) -> tuple[str, str]:
    """*month*'s bounds; with ``adjoins``, the existing months next to it decide the edges they share."""
    lower, upper = table.bounds(month)
    if table.adjoins:
        before = await _partition_bounds(session, table.name(_add_months(month, -1)))
        after = await _partition_bounds(session, table.name(_add_months(month, 1)))
        lower = before[1] if before else lower
        upper = after[0] if after else upper
    return lower, upper


async def _partition_bounds(session: AsyncSession, name: str) -> tuple[str, str] | None:
    """``(FROM, TO)`` of the range partition *name* as PostgreSQL prints them; None when it is not one.

    The bounds print in the session's ``DateStyle``; ISO while they are read
    (and the caller's style put back), so they are valid literals again.
    """
    style = await session.scalar(text("SELECT current_setting('DateStyle')"))
    await session.execute(text("SELECT set_config('DateStyle', 'ISO, MDY', true)"))
    try:
        expr = await session.scalar(
            text(
                "SELECT pg_get_expr(relpartbound, oid) FROM pg_class WHERE oid = to_regclass(:name) AND relispartition"
            ),
            {"name": name},
        )
    finally:
        await session.execute(text("SELECT set_config('DateStyle', :style, true)"), {"style": style})
    match = _PARTITION_BOUNDS.search(expr or "")
    return (match[1], match[2]) if match else None


async def _add_exclusions(session: AsyncSession, plan: _Plan) -> None:
    """``CHECK (NOT (key in the month)) NOT VALID`` on each default: an instant ``ACCESS EXCLUSIVE``, no scan.

    From then on a row of the month cannot enter (nor be updated in) the
    default: a write of the month fails until the month is attached. Only
    used alone (step 1) for a month that has not begun and has no rows
    waiting; else under the lock of :func:`_attach_locked`.
    """
    present = set(await _present_exclusions(session, plan.exclusions()))
    for table in plan.tables:
        name = exclusion_name(plan.month)
        if (table.default, name) in present or not await exists(session, table.default):
            continue
        await session.execute(
            text(
                f"ALTER TABLE {_checked(table.default)} ADD CONSTRAINT {_checked(name)}"
                f" CHECK (NOT ({_between(table, plan.of(table))})) NOT VALID"
            )
        )


async def _attach_locked(session: AsyncSession, group: SiblingGroup, plan: _Plan) -> dict[str, int]:
    """Attach *plan*'s month in one step, its tables' writers waiting (never failing) until it commits.

    For a month with rows waiting in a default, or one that has begun. The
    tables' parents (and defaults) are locked ``EXCLUSIVE`` first, before
    any writer routes a row: readers go on, writers of these tables (of every
    month) wait for the step. A row routed to the default before the attach
    would fail its new partition constraint after it, so the lock is on the
    parent, not only the default. The tables pointing into the waiting ones
    are locked against writes too; the month's waiting rows move into holding
    tables (the tables that point at others first). Then the exclusion
    ``CHECK`` is added and validated under that lock (a scan of the default
    that only the waiting writers notice), the month is attached without a
    second scan, the constraint dropped, and the held rows inserted again
    through the parents (referenced tables first). Readers see the rows in
    the default until the step commits.
    """
    await _lock_ahead(session, group)
    await _lock(session, dict.fromkeys(table.parent for table in plan.tables), "EXCLUSIVE")
    await _lock(session, [table.default for table in plan.tables], "EXCLUSIVE")
    held: list[_Held] = []
    if plan.waiting:
        await _lock(session, _children_of(group, list(plan.waiting)), "SHARE ROW EXCLUSIVE")
        await _check_split_references(session, group, list(plan.waiting), plan)  # again, under the locks
        held = await _hold(session, list(plan.waiting), plan)
    await _add_exclusions(session, plan)
    await _validate(session, plan)
    await _create_and_attach(session, plan)
    return await _reinsert(session, held, plan.month)


async def _attach_checked(session: AsyncSession, group: SiblingGroup, plan: _Plan) -> dict[str, int]:
    """Step 2 of a month that has not begun: validate the exclusion step 1 added, then attach.

    ``VALIDATE CONSTRAINT`` scans the default under ``SHARE UPDATE
    EXCLUSIVE`` (reads and writes go on) *before* the group's locks are taken:
    a writer that holds one of those tables would otherwise wait for the
    whole scan. With the valid ``CHECK`` the ``ATTACH`` skips its own scan, so
    the default's ``ACCESS EXCLUSIVE`` lasts an instant; the constraint is
    dropped again. No row of the month is in the default (the plan saw none,
    and the exclusion has kept them out since), so nothing moves.
    """
    await _validate(session, plan)
    await _lock_ahead(session, group)
    await _create_and_attach(session, plan)
    return {}


async def _create_and_attach(session: AsyncSession, plan: _Plan) -> None:
    """Create *plan*'s tables, attach them (referenced tables first) and drop the exclusions."""
    for table in plan.tables:
        await session.execute(
            text(
                f"CREATE TABLE {_checked(table.name(plan.month))}"
                f" (LIKE {_checked(table.parent)} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
            )
        )
    for table in plan.tables:  # referenced tables first: the attach of a referencing one checks its keys
        lower, upper = (_checked(b, _LITERAL) for b in plan.of(table))
        await session.execute(
            text(
                f"ALTER TABLE {_checked(table.parent)} ATTACH PARTITION {_checked(table.name(plan.month))}"
                f" FOR VALUES FROM ('{lower}') TO ('{upper}')"
            )
        )
    await _drop_constraints(session, await _present_exclusions(session, plan.exclusions()))


async def _validate(session: AsyncSession, plan: _Plan) -> None:
    for default, name in await _present_exclusions(session, plan.exclusions()):
        await session.execute(text(f"ALTER TABLE {_checked(default)} VALIDATE CONSTRAINT {_checked(name)}"))


@dataclass(frozen=True, slots=True)
class _Held:
    """A month's rows of one table, moved out of its default into a temporary table until the month is attached."""

    table: MonthTable
    holding: str
    columns: str


async def _hold(session: AsyncSession, waiting: list[MonthTable], plan: _Plan) -> list[_Held]:
    """Move the month's rows of *waiting* out of their defaults, the tables that point at others first."""
    held: list[_Held] = []
    for index in reversed(range(len(waiting))):  # rows that point at others leave first: nothing cascades into them
        table = waiting[index]
        holding = f"_partition_hold_{plan.month:%Y_%m}_{index}"
        columns = await _columns(session, table.parent)
        await session.execute(text(f"CREATE TEMPORARY TABLE {holding} (LIKE {_checked(table.parent)}) ON COMMIT DROP"))
        await session.execute(
            text(
                f"WITH moved AS (DELETE FROM {_checked(table.default)} WHERE {_between(table, plan.of(table))}"  # noqa: S608
                f" RETURNING {columns}) INSERT INTO {holding} ({columns}) SELECT {columns} FROM moved"
            )
        )
        held.append(_Held(table, holding, columns))
    return held


async def _reinsert(session: AsyncSession, held: list[_Held], month: date) -> dict[str, int]:
    """Insert the held rows through their parents (referenced tables first), then drop the holding tables."""
    moved: dict[str, int] = {}
    for item in reversed(held):
        target = item.table.name(month) if item.table.reinsert_into_child else item.table.parent
        result = await session.execute(
            text(
                f"INSERT INTO {_checked(target)} ({item.columns}) OVERRIDING SYSTEM VALUE"  # noqa: S608
                f" SELECT {item.columns} FROM {item.holding}"
            )
        )
        await session.execute(text(f"DROP TABLE {item.holding}"))
        moved[item.table.name(month)] = int(getattr(result, "rowcount", 0) or 0)
    return moved


async def _present_exclusions(session: AsyncSession, wanted: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Those of *wanted* (``(table, constraint)``) that exist, in the order given."""
    if not wanted:
        return []
    rows = await session.execute(
        text(
            "SELECT w.t, w.c FROM unnest(CAST(:tables AS text[]), CAST(:names AS text[])) AS w(t, c)"
            " JOIN pg_constraint k ON k.conrelid = to_regclass(w.t) AND k.conname = w.c"
        ),
        {"tables": [t for t, _c in wanted], "names": [c for _t, c in wanted]},
    )
    present = {(str(t), str(c)) for t, c in rows.all()}
    return [item for item in wanted if item in present]


async def _leftover_exclusions(session: AsyncSession, group: SiblingGroup) -> list[tuple[str, str]]:
    """The exclusion constraints a run that stopped half-way left on the group's defaults."""
    defaults = [table.default for table in group.tables]
    rows = await session.execute(
        text(
            "SELECT d, k.conname FROM unnest(CAST(:defaults AS text[])) AS d"
            " JOIN pg_constraint k ON k.conrelid = to_regclass(d)"
            " WHERE k.contype = 'c' AND starts_with(k.conname, :prefix) ORDER BY d, k.conname"
        ),
        {"defaults": defaults, "prefix": _EXCLUSION_PREFIX},
    )
    return [(str(d), str(name)) for d, name in rows.all()]


async def drop_leftover_exclusions(session: AsyncSession, group: SiblingGroup) -> list[tuple[str, str]]:
    """Drop the ``ck_attach_*`` constraints a stopped or failed run left on *group*'s defaults; those dropped.

    For the periodic clean-up: such a constraint refuses writes of its month
    into the default until it goes. Nothing is done while a run holds the
    group's lock (it drops its own). Nothing is reported when the drop failed.
    The caller commits.

    A benign race: a run commits step 1 and gives up the group's lock until
    it takes it again for step 2; if this clean-up takes the lock in between
    it drops that fresh constraint, and step 2 then attaches with a scan of
    the default (or the run stops and the next one tries again).
    """
    if not await _locked(session, group):
        return []
    leftover = await _leftover_exclusions(session, group)
    return leftover if await _drop_exclusions(session, group, leftover) else []


async def catch_up(session: AsyncSession, group: SiblingGroup, *, commit: bool = False) -> list[str]:
    """The current month and the months waiting in a default, when any is missing; the partitions created.

    For the periodic clean-up, so a month that has begun, or rows that wait
    (a step that timed out at the daily run), are attached within minutes,
    not a day later. Bounded: only when the current month lacks a partition
    or a default holds rows of a month, each step with the group's short
    ``lock_timeout``, nothing while another run holds the group's lock, and
    nothing for a group whose list level does not exist yet (a kind not in
    use). A blocked month stays in the default and is tried again each run.
    """
    for table in group.tables:
        if table.level is not None and not await exists(session, table.parent):
            return []
    month = _current_month()
    begun = [month] if await missing(session, [t.name(month) for t in group.tables]) else []
    if not begun and not await _waiting_months(session, group):
        return []
    return await ensure(session, group, begun, commit=commit)


async def _drop_exclusions(session: AsyncSession, group: SiblingGroup, exclusions: list[tuple[str, str]]) -> bool:
    """Drop *exclusions* that still exist, in a step of their own; False when every try failed (logged)."""
    if not exclusions:
        return True
    for attempt in range(1, _DROP_ATTEMPTS + 1):
        try:
            async with _step(session, group):
                await _drop_constraints(session, await _present_exclusions(session, exclusions))
            return True
        except Exception as exc:  # noqa: BLE001 - retried; a constraint left behind is dropped by the next run
            logger.warning(
                "Could not drop the partition constraints %s (attempt %d): %s", exclusions, attempt, _db_error(exc)
            )
    return False


async def _drop_constraints(session: AsyncSession, constraints: list[tuple[str, str]]) -> None:
    for table, name in constraints:
        await session.execute(text(f"ALTER TABLE {_checked(table)} DROP CONSTRAINT {_checked(name)}"))


def _children_of(group: SiblingGroup, tables: list[MonthTable]) -> list[str]:
    """The parents of the tables that point at any of *tables*, in group order."""
    pointing = {ref.child for ref in group.references if group.tables[ref.parent] in tables}
    return [group.tables[i].parent for i in sorted(pointing)]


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


async def _has_waiting_rows(session: AsyncSession, table: MonthTable, bounds: tuple[str, str]) -> bool:
    if not await exists(session, table.default):
        return False
    return bool(
        await session.scalar(
            text(f"SELECT EXISTS (SELECT 1 FROM {_checked(table.default)} WHERE {_between(table, bounds)})")  # noqa: S608
        )
    )


def _join_on(ref: Reference) -> str:
    return " AND ".join(
        f"c.{_checked(c)} = p.{_checked(p)}" for c, p in zip(ref.child_columns, ref.parent_columns, strict=True)
    )


async def _check_split_references(
    session: AsyncSession, group: SiblingGroup, waiting: list[MonthTable], plan: _Plan
) -> None:
    """Raise :class:`PartitionBlockedError` when a row that is not moved points at a row that is."""
    for ref in group.references:
        parent, child = group.tables[ref.parent], group.tables[ref.child]
        if parent not in waiting:
            continue
        found = await session.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {_checked(child.parent)} c"  # noqa: S608
                f" JOIN {_checked(parent.default)} p ON {_join_on(ref)}"
                f" WHERE {_between(parent, plan.of(parent), 'p')}"
                f" AND NOT (c.tableoid = to_regclass(:child_default) AND {_between(child, plan.of(child), 'c')}))"
            ),
            {"child_default": child.default},
        )
        if found:
            raise PartitionBlockedError(f"rows of {child.parent} outside the month point at rows of {parent.default}")
