"""Capture every SQL statement a service call runs (SQLAlchemy cursor events), and explain the slowest one.

:class:`StatementCapture` listens on the application's engine while it is
active: ``before_cursor_execute`` notes the start, ``after_cursor_execute`` the
duration, the SQL text and the DBAPI parameters. :func:`explain` runs
``EXPLAIN (ANALYZE, BUFFERS)`` on a captured statement with the same
parameters, inside a transaction it rolls back, under a ``statement_timeout``,
after replaying the ``set_config`` calls the call made before it (the vector
search settings: ``hnsw.ef_search``, iterative scans), so the plan is the one
the call got. Writes are explained only on request (they run, then roll back).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.ext.asyncio import AsyncEngine

#: Statements that are plumbing, not queries: never "the slowest statement".
_PLUMBING = (
    "SET ", "SAVEPOINT", "RELEASE", "ROLLBACK", "BEGIN", "COMMIT", "SHOW ", "SELECT PG_ADVISORY", "RESET ",
    "SELECT SET_CONFIG",
)  # fmt: skip
#: Statements that read only (a plan of anything else runs a write).
_READS = ("SELECT", "WITH", "(SELECT")
#: The longest SQL text kept in a result file.
SQL_KEEP = 4_000
#: The longest plan kept in a result file (lines).
PLAN_LINES = 120


@dataclass(slots=True)
class Statement:
    sql: str
    parameters: Any
    ms: float
    executemany: bool

    @property
    def head(self) -> str:
        return self.sql.lstrip()[:40].upper()

    @property
    def is_query(self) -> bool:
        return not self.executemany and not self.head.startswith(_PLUMBING)

    @property
    def is_setting(self) -> bool:
        return self.head.startswith(("SELECT SET_CONFIG", "SET "))

    @property
    def is_read(self) -> bool:
        return self.head.startswith(_READS)


@dataclass(slots=True)
class StatementCapture:
    """Collects the statements run on *engine* between :meth:`start` and :meth:`stop`."""

    engine: AsyncEngine
    statements: list[Statement] = field(default_factory=list)
    _active: bool = False

    def __post_init__(self) -> None:
        sync: Engine = self.engine.sync_engine
        event.listen(sync, "before_cursor_execute", self._before)
        event.listen(sync, "after_cursor_execute", self._after)

    def close(self) -> None:
        sync: Engine = self.engine.sync_engine
        event.remove(sync, "before_cursor_execute", self._before)
        event.remove(sync, "after_cursor_execute", self._after)

    def start(self) -> None:
        self.statements = []
        self._active = True

    def stop(self) -> list[Statement]:
        self._active = False
        return self.statements

    def _before(self, conn: Connection, _cursor: Any, _sql: str, _params: Any, _context: Any, _many: bool) -> None:
        if self._active:
            conn.info.setdefault("bench_started", []).append(time.perf_counter())

    def _after(self, conn: Connection, _cursor: Any, sql: str, params: Any, _context: Any, many: bool) -> None:
        if not self._active:
            return
        stack = conn.info.get("bench_started") or []
        if not stack:
            return
        started = stack.pop()
        self.statements.append(Statement(sql, params, (time.perf_counter() - started) * 1000, many))


def slowest(statements: list[Statement]) -> Statement | None:
    """The slowest query among *statements* (plumbing left out)."""
    queries = [s for s in statements if s.is_query]
    return max(queries, key=lambda s: s.ms) if queries else None


async def explain(
    engine: AsyncEngine,
    statements: list[Statement],
    target: Statement,
    *,
    timeout_ms: int,
    writes: bool = False,
) -> str:
    """``EXPLAIN (ANALYZE, BUFFERS)`` of *target*, one of *statements*, with its parameters; rolled back.

    The settings the call made before *target* are replayed first, and the
    plan runs under *timeout_ms*. A write is explained only when *writes* is set.
    """
    if not target.is_read and not writes:
        return "(not explained: a write; pass --explain-writes)"
    settings = [s for s in statements[: statements.index(target)] if s.is_setting]
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            await conn.exec_driver_sql(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            for setting in settings:
                await conn.exec_driver_sql(setting.sql, setting.parameters)
            result = await conn.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS) {target.sql}", target.parameters)
            lines = [str(row[0]) for row in result]
        except Exception as exc:  # noqa: BLE001 - a plan that cannot be taken is reported, not fatal
            lines = [f"(no plan: {type(exc).__name__}: {str(exc).splitlines()[0][:300]})"]
        finally:
            await transaction.rollback()
    if len(lines) > PLAN_LINES:
        lines = [*lines[:PLAN_LINES], f"... {len(lines) - PLAN_LINES} more lines"]
    return "\n".join(lines)
