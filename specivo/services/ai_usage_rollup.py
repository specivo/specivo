"""Where the AI usage sums are read from: the daily rollup when it can answer, else the entries.

``ai_usage_daily`` (:class:`specivo.models.ai_usage_daily.AiUsageDaily`) holds
the counted entries summed per day and per :data:`ROLLUP_KEYS`; the triggers
on the entries append each write's signed sums to ``ai_usage_daily_delta``,
and :func:`compact_rollup` folds those into the rollup about every minute.
Readers read both together (:data:`_LIVE`: the rollup plus the pending
deltas, summed per key, keys with no entries left out), so a sum is exact
the moment a write commits, whether or not the compactor has run.

Readers build their conditions and group columns over ``AiUsageEntry`` as
before and ask :func:`usage_source` for a :class:`UsageSource`: the rollup
when every column the conditions and groups use is a key of it, the entries
otherwise (a filter or grouping on the issue, the branch, the session, the
source or the reporter; an issue visibility rule; a subquery that reads the
entries; raw SQL text). The two give the same sums, so a reader never needs
to know which one it got:

- the rollup holds the counted entries only: ``excluded_at IS NULL`` is true
  for every row of it, and any other use of ``excluded_at`` (the excluded
  entries) reads the entries;
- :meth:`UsageSource.entries` is ``count(*)`` on the entries and
  ``sum(entries)`` on the rollup, and so on for the other sums
  (:meth:`UsageSource.unpriced`, :meth:`UsageSource.tokens`, ...).

The adaptation fails closed: anything it cannot prove maps onto rollup keys
(text, a column without a table, an alias of the entries) means the entries.

:func:`rollup_reads` turns the rollup off for a block (the tests compare both
paths); :func:`rollup_drift` and :func:`rebuild_rollup` check and rebuild the
rollup from the entries (``python -m specivo.cli.ai_usage_rollup``).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, Column, Table, cast, func, select, text, true, union_all
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BinaryExpression, ClauseElement, ColumnClause, ColumnElement, Null, TextClause
from sqlalchemy.sql.selectable import FromClause

from specivo.core.ai_pricing import TOKEN_CLASSES
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.lock_timeout import local_lock_timeout
from specivo.models.ai_usage_daily import ROLLUP_KEYS, AiUsageDaily, ai_usage_daily_delta
from specivo.models.ai_usage_entry import AiUsageEntry

logger = logging.getLogger(__name__)

_ENTRIES: Table = AiUsageEntry.__table__  # type: ignore[assignment]
_ROLLUP: Table = AiUsageDaily.__table__  # type: ignore[assignment]
_DELTA: Table = ai_usage_daily_delta

#: The sum columns of the rollup and the delta log (the amounts are numeric, the rest bigint).
SUM_COLUMNS: tuple[str, ...] = (
    "entries",
    "unpriced_entries",
    "request_count",
    *TOKEN_CLASSES,
    "marginal_amount",
    "api_equivalent_amount",
)
_AMOUNTS = frozenset({"marginal_amount", "api_equivalent_amount"})


def _arm(table: Table) -> Any:
    return select(*(table.c[k] for k in ROLLUP_KEYS), *(table.c[s] for s in SUM_COLUMNS))


def _total(column: Any, name: str) -> Any:
    total = func.sum(column)
    return (total if name in _AMOUNTS else cast(total, BigInteger)).label(name)


_pending = union_all(_arm(_ROLLUP), _arm(_DELTA)).subquery("ai_usage_pending")
#: The rollup with the pending deltas folded in, per key: what the rollup will hold once compacted.
#: Conditions on the keys are pushed below the grouping into both tables by the planner.
_LIVE = (
    select(*(_pending.c[k] for k in ROLLUP_KEYS), *(_total(_pending.c[s], s) for s in SUM_COLUMNS))
    .group_by(*(_pending.c[k] for k in ROLLUP_KEYS))
    .having(func.sum(_pending.c.entries) != 0)
    .subquery("ai_usage_live")
)
#: Entry column name -> the column standing in for it in conditions and groupings.
_STAND_INS: dict[str, Any] = {name: _LIVE.c[name] for name in ROLLUP_KEYS}

_enabled: ContextVar[bool] = ContextVar("ai_usage_rollup_reads", default=True)


@contextmanager
def rollup_reads(enabled: bool) -> Iterator[None]:
    """Read the sums from the rollup (True, the default) or always from the entries (False) inside the block."""
    token = _enabled.set(enabled)
    try:
        yield
    finally:
        _enabled.reset(token)


def rollup_enabled() -> bool:
    """Whether reads may use the rollup here (see :func:`rollup_reads`)."""
    return _enabled.get()


class _NotInRollupError(Exception):
    """A clause uses something of the entries that the rollup does not hold, or something it cannot vouch for."""


def _from_entries(element: Any) -> bool:
    """Whether *element* (a FROM item) is the entries table or anything built on it (an alias, a subquery)."""
    return isinstance(element, FromClause) and (element is _ENTRIES or element.is_derived_from(_ENTRIES))


def _is_entries_column(element: Any, name: str | None = None) -> bool:
    return isinstance(element, Column) and element.table is _ENTRIES and (name is None or element.name == name)


def _is_not_excluded(element: Any) -> bool:
    """Exactly ``ai_usage_entries.excluded_at IS NULL``."""
    return (
        isinstance(element, BinaryExpression)
        and element.operator is operators.is_
        and _is_entries_column(element.left, "excluded_at")
        and isinstance(element.right, Null)
    )


def _unprovable(element: Any) -> bool:
    """Raw SQL text, the entries as a FROM item (aliased or in a subquery), or a column of no table or of those."""
    if isinstance(element, TextClause) or _from_entries(element):
        return True
    return isinstance(element, ColumnClause) and (element.table is None or _from_entries(element.table))


def _stand_in(element: Any, **_kw: Any) -> Any:
    """The rollup's replacement of *element* (``None``: keep it, descend); raises for what has none."""
    if _is_not_excluded(element):
        # The rollup holds the counted entries only: "not excluded" is every row of it.
        return true()
    if _is_entries_column(element):
        stand_in = _STAND_INS.get(element.name)
        if stand_in is None:
            raise _NotInRollupError
        return stand_in
    if _unprovable(element):
        raise _NotInRollupError
    return None


def _check_adapted(expr: Any) -> None:
    """Fail closed: after adapting, nothing may still read the entries or be raw text."""
    if any(_unprovable(element) for element in visitors.iterate(expr)):
        raise _NotInRollupError


def _adapt(clause: Any) -> Any:
    expr = clause.__clause_element__() if hasattr(clause, "__clause_element__") else clause
    opts: dict[str, Any] = {}
    adapted = visitors.replacement_traverse(expr, opts, _stand_in)
    _check_adapted(adapted)
    return adapted


@dataclass(frozen=True)
class UsageSource:
    """The table a sum is read from, with the reader's conditions and columns expressed over it."""

    rollup: bool
    conditions: list[Any]

    @property
    def table(self) -> Any:
        return _LIVE if self.rollup else _ENTRIES

    def column(self, clause: Any) -> Any:
        """*clause* (over ``AiUsageEntry``) over this source; only columns given to :func:`usage_source`."""
        return _adapt(clause) if self.rollup else clause

    def entries(self) -> ColumnElement[Any]:
        return func.coalesce(func.sum(_LIVE.c.entries), 0) if self.rollup else func.count()

    def unpriced(self) -> ColumnElement[Any]:
        if self.rollup:
            return func.coalesce(func.sum(_LIVE.c.unpriced_entries), 0)
        return func.count().filter(AiUsageEntry.cost_basis == "unpriced")

    def requests(self) -> ColumnElement[Any]:
        column = _LIVE.c.request_count if self.rollup else AiUsageEntry.request_count
        return func.coalesce(func.sum(column), 0)

    def tokens(self, token_class: str) -> ColumnElement[Any]:
        """The sum of one class over both buckets."""
        column = _LIVE.c[token_class] if self.rollup else AiUsageEntry.class_total(token_class)
        return func.coalesce(func.sum(column), 0)

    def marginal(self) -> ColumnElement[Any]:
        """``NULL`` for a group whose entries have no marginal amount, as ``sum`` over the entries gives."""
        return func.sum(_LIVE.c.marginal_amount if self.rollup else AiUsageEntry.marginal_amount)

    def api(self) -> ColumnElement[Any]:
        return func.sum(_LIVE.c.api_equivalent_amount if self.rollup else AiUsageEntry.api_equivalent_amount)


def usage_source(conditions: Sequence[Any], columns: Sequence[Any] = (), laterals: Sequence[Any] = ()) -> UsageSource:
    """The rollup with *conditions* adapted to it when they and *columns* use rollup keys only; else the entries.

    *columns* are the group and filter expressions the reader will pass to
    :meth:`UsageSource.column`. *laterals* (joins on the entries' columns, a
    report's release or sprint) always mean the entries.
    """
    if _enabled.get() and not laterals:
        try:
            for column in columns:
                _adapt(column)
            return UsageSource(rollup=True, conditions=[_adapt(c) for c in conditions])
        except _NotInRollupError:
            pass
    return UsageSource(rollup=False, conditions=list(conditions))


async def grouped_sums(
    session: AsyncSession, conditions: Sequence[Any], keys: dict[str, Any], laterals: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    """One dict per group of *keys* (name -> expression over the entries): the key values by name, plus
    ``entries``, ``unpriced``, ``requests``, ``tokens`` (per class), ``marginal`` and ``api``.

    From the rollup when it holds every key and condition. *laterals* are
    left-joined (``LEFT JOIN LATERAL ... ON true``) for keys that need them,
    on the entries.
    """
    source = usage_source(conditions, list(keys.values()), laterals)
    names = list(keys)
    exprs = [source.column(keys[n]) for n in names]
    stmt: Any = select(
        *[e.label(f"k_{n}") for n, e in zip(names, exprs, strict=True)],
        source.entries().label("entries"),
        source.unpriced().label("unpriced"),
        source.requests().label("requests"),
        *[source.tokens(c).label(f"t_{c}") for c in TOKEN_CLASSES],
        source.marginal().label("marginal"),
        source.api().label("api"),
    ).select_from(source.table)
    for lateral in laterals:
        stmt = stmt.outerjoin(lateral, true())
    stmt = stmt.where(*source.conditions).group_by(*exprs)
    out: list[dict[str, Any]] = []
    for row in (await session.execute(stmt)).mappings():
        item = {n: row[f"k_{n}"] for n in names}
        item.update(
            entries=int(row["entries"]),
            unpriced=int(row["unpriced"]),
            requests=int(row["requests"]),
            tokens={c: int(row[f"t_{c}"]) for c in TOKEN_CLASSES},
            marginal=row["marginal"],
            api=row["api"],
        )
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Compaction, check and rebuild
# ---------------------------------------------------------------------------

#: Per sum column: its value for one entry row ``e`` (the triggers' expressions, migration 0149).
_ENTRY_SUMS: dict[str, str] = {
    "entries": "1",
    "unpriced_entries": "(e.cost_basis = 'unpriced')::int",
    "request_count": "e.request_count",
    **{c: f"e.{c} + coalesce((e.long_context ->> '{c}')::bigint, 0)" for c in TOKEN_CLASSES},
    "marginal_amount": "e.marginal_amount",
    "api_equivalent_amount": "e.api_equivalent_amount",
}
_KEYS_SQL = ", ".join(ROLLUP_KEYS)
_SUMS_SQL = ", ".join(SUM_COLUMNS)
_LOCK_NAMESPACE = int(LockNamespace.AI_USAGE_ROLLUP)
#: How long a rebuild waits for the entries' writers and the compactor before it gives up.
REBUILD_LOCK_TIMEOUT = "30s"


class RollupBusyError(Exception):
    """A rebuild could not take its locks within :data:`REBUILD_LOCK_TIMEOUT` (long-running writers)."""


def _from_entries_sql() -> str:
    """The rollup's rows computed from the entries (the backfill's query)."""
    keys = ", ".join(f"e.{k}" for k in ROLLUP_KEYS)
    sums = ", ".join(f"sum({expr}) AS {name}" for name, expr in _ENTRY_SUMS.items())
    # Fixed column names only, never a value.
    return f"SELECT {keys}, {sums} FROM public.ai_usage_entries e WHERE e.excluded_at IS NULL GROUP BY {keys}"  # noqa: S608


def _added(name: str) -> str:
    """The upsert of sum *name*: partial sums add up, and an amount is NULL only when both parts are."""
    if name in _AMOUNTS:
        return (
            f"{name} = CASE WHEN d.{name} IS NULL THEN EXCLUDED.{name} "
            f"WHEN EXCLUDED.{name} IS NULL THEN d.{name} ELSE d.{name} + EXCLUDED.{name} END"
        )
    return f"{name} = d.{name} + EXCLUDED.{name}"


def _compact_sql() -> str:
    totals = ", ".join(f"sum(m.{s}) AS {s}" for s in SUM_COLUMNS)
    changed = " OR ".join(f"coalesce(sum(m.{s}), 0) <> 0" for s in SUM_COLUMNS)
    added = ", ".join(_added(s) for s in SUM_COLUMNS)
    # Fixed column names only, never a value. Under READ COMMITTED the DELETE removes the deltas its
    # snapshot sees, exactly the ones folded here; a delta committed after it stays for the next run.
    return f"""
        WITH moved AS (
            DELETE FROM public.ai_usage_daily_delta RETURNING {_KEYS_SQL}, {_SUMS_SQL}
        ),
        folded AS (
            SELECT {_KEYS_SQL}, {totals} FROM moved m
            GROUP BY {_KEYS_SQL} HAVING {changed}
        ),
        upserted AS (
            INSERT INTO public.ai_usage_daily AS d ({_KEYS_SQL}, {_SUMS_SQL})
            SELECT {_KEYS_SQL}, {_SUMS_SQL} FROM folded ORDER BY {_KEYS_SQL}
            ON CONFLICT ({_KEYS_SQL}) DO UPDATE SET {added}
            RETURNING d.id, d.entries
        )
        SELECT (SELECT count(*) FROM moved) AS moved,
               (SELECT count(*) FROM upserted) AS keys,
               (SELECT array_agg(id) FROM upserted WHERE entries = 0) AS emptied
    """  # noqa: S608


@dataclass(frozen=True)
class Compaction:
    """One run of :func:`compact_rollup`: delta rows moved, rollup keys written, keys deleted (no entries left)."""

    moved: int
    keys: int
    deleted: int


async def compact_rollup(session: AsyncSession) -> Compaction | None:
    """Fold the pending deltas into the rollup; None when another compaction or a rebuild holds the lock.

    One statement moves every delta the transaction's snapshot sees and adds
    it per key (in key order); a second deletes the keys left with no
    entries. Under a transaction-level advisory lock, so only one runs at a
    time. Writers never wait for it: they only append deltas. Readers see the
    rollup and the deltas together before and after it commits, so their
    sums do not change. The caller commits.
    """
    acquired = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(:namespace, 0)"), {"namespace": _LOCK_NAMESPACE}
    )
    if not acquired:
        return None
    row = (await session.execute(text(_compact_sql()))).one()
    emptied = list(row.emptied or ())
    if emptied:
        await session.execute(
            text("DELETE FROM public.ai_usage_daily WHERE id = ANY(:ids) AND entries = 0"), {"ids": emptied}
        )
    return Compaction(moved=int(row.moved), keys=int(row.keys), deleted=len(emptied))


async def pending_deltas(session: AsyncSession) -> int:
    """How many delta rows wait for the compactor (a full count of the log; for an operator or a test)."""
    return int(await session.scalar(select(func.count()).select_from(_DELTA)) or 0)


#: A pending delta older than this means the compactor (beat, every minute) has not been running.
STALE_AFTER = timedelta(minutes=15)
#: How long the dashboard waits for the delta log (a rebuild holds it locked) before showing nothing.
STATUS_LOCK_TIMEOUT = "200ms"


@dataclass(frozen=True)
class RollupStatus:
    """The delta log at a glance: rows waiting for the compactor and when the oldest was appended."""

    pending: int
    oldest: datetime | None

    def age(self, now: datetime) -> timedelta | None:
        return None if self.oldest is None else now - self.oldest

    def age_minutes(self, now: datetime) -> int | None:
        age = self.age(now)
        return None if age is None else int(age.total_seconds() // 60)

    def stale(self, now: datetime) -> bool:
        """Whether the oldest pending delta waited longer than :data:`STALE_AFTER` (the compactor is not running)."""
        age = self.age(now)
        return age is not None and age > STALE_AFTER


async def rollup_status(session: AsyncSession) -> RollupStatus | None:
    """:class:`RollupStatus` for the admin dashboard; None (logged) when it cannot be read quickly."""
    try:
        # A savepoint, so a lock timeout leaves the dashboard's transaction usable; releasing it
        # would keep a plain SET LOCAL for the rest of the page.
        async with session.begin_nested(), local_lock_timeout(session, STATUS_LOCK_TIMEOUT):
            count, oldest = (await session.execute(select(func.count(), func.min(_DELTA.c.created_at)))).one()
    except DBAPIError:
        logger.warning("Could not read the AI usage delta log", exc_info=True)
        return None
    return RollupStatus(pending=int(count or 0), oldest=oldest)


async def rollup_drift(session: AsyncSession, *, limit: int = 20) -> tuple[int, list[dict[str, Any]]]:
    """Keys where the rollup plus its pending deltas and the entries disagree: their number, and up to *limit*.

    A full comparison in one statement (so one snapshot): one grouped pass
    over the counted entries and one over the rollup and the deltas; for an
    operator or a test, never a request.
    """
    sums = ", ".join(f"r.{s}" for s in SUM_COLUMNS)
    have_sums = ", ".join(f"sum(u.{s}) AS {s}" for s in SUM_COLUMNS)
    nonzero = " OR ".join(f"coalesce(sum(u.{s}), 0) <> 0" for s in SUM_COLUMNS)
    # Fixed column names only, never a value.
    sql = f"""
        WITH want AS ({_from_entries_sql()}),
        have AS (
            SELECT {_KEYS_SQL}, {have_sums}
            FROM (
                SELECT {_KEYS_SQL}, {_SUMS_SQL} FROM public.ai_usage_daily
                UNION ALL
                SELECT {_KEYS_SQL}, {_SUMS_SQL} FROM public.ai_usage_daily_delta
            ) u
            GROUP BY {_KEYS_SQL}
            HAVING {nonzero}
        ),
        diff AS (
            (SELECT 'missing_or_wrong' AS problem, * FROM (SELECT * FROM want EXCEPT ALL SELECT * FROM have) w)
            UNION ALL
            (SELECT 'extra_or_wrong' AS problem, * FROM (SELECT * FROM have EXCEPT ALL SELECT * FROM want) h)
        )
        SELECT (SELECT count(*) FROM diff) AS n, r.problem, {", ".join(f"r.{k}" for k in ROLLUP_KEYS)}, {sums}
        FROM diff r LIMIT :limit
    """  # noqa: S608
    rows = (await session.execute(text(sql), {"limit": limit})).mappings().all()
    if not rows:
        return 0, []
    return int(rows[0]["n"]), [{k: v for k, v in row.items() if k != "n"} for row in rows]


@asynccontextmanager
async def _lock_timeout(session: AsyncSession, value: str) -> AsyncIterator[None]:
    """Run the block with ``lock_timeout`` *value*; a timeout raises :class:`RollupBusyError`."""
    async with local_lock_timeout(session, value):
        try:
            yield
        except DBAPIError as exc:
            if "lock timeout" in str(exc):
                raise RollupBusyError(
                    f"waited {value} for transactions writing AI usage entries (or for a compaction) to end"
                ) from exc
            raise


async def rebuild_rollup(session: AsyncSession, *, lock_timeout: str = REBUILD_LOCK_TIMEOUT) -> int:
    """Replace the rollup and its pending deltas with the sums of the entries; rows written. The caller commits.

    Takes the compactor's lock and blocks writes to the entries until the
    transaction ends (``SHARE ROW EXCLUSIVE``; reads of the entries go on),
    so no write falls between the truncation and the insert. ``TRUNCATE``
    locks the rollup and the delta log exclusively, so every read that uses
    the rollup (the budget check, most reports) waits until the rebuild
    commits, too. Waits at most
    *lock_timeout* for each lock (writers in long transactions), then raises
    :class:`RollupBusyError` with nothing changed.
    """
    async with _lock_timeout(session, lock_timeout):
        await session.execute(text("SELECT pg_advisory_xact_lock(:namespace, 0)"), {"namespace": _LOCK_NAMESPACE})
        await session.execute(text("LOCK TABLE public.ai_usage_entries IN SHARE ROW EXCLUSIVE MODE"))
        await session.execute(text("TRUNCATE public.ai_usage_daily, public.ai_usage_daily_delta"))
    result = await session.execute(
        text(f"INSERT INTO public.ai_usage_daily ({_KEYS_SQL}, {_SUMS_SQL}) {_from_entries_sql()}")
    )
    return int(getattr(result, "rowcount", 0) or 0)


def is_rollup_clause(clause: ClauseElement) -> bool:
    """Whether *clause* reads the rollup (tests assert the path a read took)."""
    return any(isinstance(e, Table) and e is _ROLLUP for e in visitors.iterate(clause))
