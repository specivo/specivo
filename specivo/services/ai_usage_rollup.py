"""Where the AI usage sums are read from: the daily rollup when it can answer, else the entries.

``ai_usage_daily`` (:class:`specivo.models.ai_usage_daily.AiUsageDaily`) holds
the counted entries summed per day and per :data:`ROLLUP_KEYS`. Readers build
their conditions and group columns over ``AiUsageEntry`` as before and ask
:func:`usage_source` for a :class:`UsageSource`: the rollup when every column
the conditions and groups use is a key of it, the entries otherwise (a filter
or grouping on the issue, the branch, the session or the source; an issue
visibility rule; a subquery that reads the entries). The two give the same
sums, so a reader never needs to know which one it got:

- the rollup holds the counted entries only: ``excluded_at IS NULL`` is true
  for every row of it, and any other use of ``excluded_at`` (the excluded
  entries) reads the entries;
- :meth:`UsageSource.entries` is ``count(*)`` on the entries and
  ``sum(entries)`` on the rollup, and so on for the other sums
  (:meth:`UsageSource.unpriced`, :meth:`UsageSource.tokens`, ...).

:func:`rollup_reads` turns the rollup off for a block (the tests compare both
paths); :func:`rollup_drift` and :func:`rebuild_rollup` check and rebuild the
rollup from the entries (``python -m specivo.cli.ai_usage_rollup``).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Column, Table, func, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BinaryExpression, ClauseElement, ColumnElement, Null

from specivo.core.ai_pricing import TOKEN_CLASSES
from specivo.models.ai_usage_daily import ROLLUP_KEYS, AiUsageDaily
from specivo.models.ai_usage_entry import AiUsageEntry

_ENTRIES: Table = AiUsageEntry.__table__  # type: ignore[assignment]
_ROLLUP: Table = AiUsageDaily.__table__  # type: ignore[assignment]
#: Entry column name -> the rollup column standing in for it in conditions and groupings.
_STAND_INS: dict[str, Any] = {name: _ROLLUP.c[name] for name in ROLLUP_KEYS}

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
    """A clause uses something of the entries that the rollup does not hold."""


def _is_entries_column(element: Any, name: str | None = None) -> bool:
    return isinstance(element, Column) and element.table is _ENTRIES and (name is None or element.name == name)


def _stand_in(element: Any, **_kw: Any) -> Any:
    """The rollup's replacement of *element* (``None``: keep it, descend); raises for what has none."""
    if isinstance(element, Table) and element is _ENTRIES:
        # A subquery over the entries themselves: its meaning would change.
        raise _NotInRollupError
    if (
        isinstance(element, BinaryExpression)
        and element.operator is operators.is_
        and _is_entries_column(element.left, "excluded_at")
        and isinstance(element.right, Null)
    ):
        # The rollup holds the counted entries only: "not excluded" is every row of it.
        return true()
    if _is_entries_column(element):
        stand_in = _STAND_INS.get(element.name)
        if stand_in is None:
            raise _NotInRollupError
        return stand_in
    return None


def _adapt(clause: Any) -> Any:
    expr = clause.__clause_element__() if hasattr(clause, "__clause_element__") else clause
    opts: dict[str, Any] = {}
    return visitors.replacement_traverse(expr, opts, _stand_in)


@dataclass(frozen=True)
class UsageSource:
    """The table a sum is read from, with the reader's conditions and columns expressed over it."""

    rollup: bool
    conditions: list[Any]

    @property
    def table(self) -> Any:
        return _ROLLUP if self.rollup else _ENTRIES

    def column(self, clause: Any) -> Any:
        """*clause* (over ``AiUsageEntry``) over this source; only columns given to :func:`usage_source`."""
        return _adapt(clause) if self.rollup else clause

    def entries(self) -> ColumnElement[Any]:
        return func.coalesce(func.sum(_ROLLUP.c.entries), 0) if self.rollup else func.count()

    def unpriced(self) -> ColumnElement[Any]:
        if self.rollup:
            return func.coalesce(func.sum(_ROLLUP.c.unpriced_entries), 0)
        return func.count().filter(AiUsageEntry.cost_basis == "unpriced")

    def requests(self) -> ColumnElement[Any]:
        column = _ROLLUP.c.request_count if self.rollup else AiUsageEntry.request_count
        return func.coalesce(func.sum(column), 0)

    def tokens(self, token_class: str) -> ColumnElement[Any]:
        """The sum of one class over both buckets."""
        column = _ROLLUP.c[token_class] if self.rollup else AiUsageEntry.class_total(token_class)
        return func.coalesce(func.sum(column), 0)

    def marginal(self) -> ColumnElement[Any]:
        """``NULL`` for a group whose entries have no marginal amount, as ``sum`` over the entries gives."""
        return func.sum(_ROLLUP.c.marginal_amount if self.rollup else AiUsageEntry.marginal_amount)

    def api(self) -> ColumnElement[Any]:
        return func.sum(_ROLLUP.c.api_equivalent_amount if self.rollup else AiUsageEntry.api_equivalent_amount)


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
# Check and rebuild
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
_SUMS_SQL = ", ".join(_ENTRY_SUMS)


def _from_entries_sql() -> str:
    """The rollup's rows computed from the entries (the backfill's query)."""
    keys = ", ".join(f"e.{k}" for k in ROLLUP_KEYS)
    sums = ", ".join(f"sum({expr}) AS {name}" for name, expr in _ENTRY_SUMS.items())
    # Fixed column names only, never a value.
    return f"SELECT {keys}, {sums} FROM ai_usage_entries e WHERE e.excluded_at IS NULL GROUP BY {keys}"  # noqa: S608


async def rollup_drift(session: AsyncSession, *, limit: int = 20) -> tuple[int, list[dict[str, Any]]]:
    """Keys where the rollup and the entries disagree: their number, and up to *limit* of them.

    A full comparison (one grouped pass over the counted entries and one over
    the rollup); for an operator or a test, never a request.
    """
    sums = ", ".join(f"r.{s}" for s in _ENTRY_SUMS)
    # Fixed column names only, never a value.
    sql = f"""
        WITH want AS ({_from_entries_sql()}),
        have AS (SELECT {_KEYS_SQL}, {_SUMS_SQL} FROM ai_usage_daily),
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


async def rebuild_rollup(session: AsyncSession) -> int:
    """Replace the rollup with the sums of the entries; the number of rows written. The caller commits.

    Blocks writes to the entries until the transaction ends (``SHARE ROW
    EXCLUSIVE``), so no write falls between the delete and the insert.
    """
    await session.execute(text("LOCK TABLE ai_usage_entries IN SHARE ROW EXCLUSIVE MODE"))
    await session.execute(text("DELETE FROM ai_usage_daily"))
    result = await session.execute(text(f"INSERT INTO ai_usage_daily ({_KEYS_SQL}, {_SUMS_SQL}) {_from_entries_sql()}"))
    return int(getattr(result, "rowcount", 0) or 0)


def is_rollup_clause(clause: ClauseElement) -> bool:
    """Whether *clause* reads the rollup table (tests assert the path a read took)."""
    return any(isinstance(e, Table) and e is _ROLLUP for e in visitors.iterate(clause))
