"""Plans of the statements a test makes the application run.

:func:`recorded` keeps the statements (with their driver parameters) run on the
test's engine inside a block; :func:`index_names` explains one of them on the
test's own connection and returns the indexes its plan reads. With
``seqscan_off`` sequential scans are priced out, so a plan on a small test
table shows whether a condition *can* use an index at all. ``joins_off`` also
prices out hash and merge joins and materialized inner sides, so a join is a
nested loop that reads its inner side once per outer row. Which side is inner,
and whether that read probes an index or reads it whole, still follows the
statistics: a test that asserts a probe gives the table rows and fresh
statistics first.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession


@contextmanager
def recorded(db: AsyncSession, needle: str) -> Iterator[list[tuple[str, Any]]]:
    """The statements containing *needle* run on *db*'s engine inside the block, with their parameters."""
    seen: list[tuple[str, Any]] = []
    engine = db.bind.sync_engine  # type: ignore[union-attr]

    def _record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if needle in statement and not statement.startswith("EXPLAIN"):
            seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def plan_nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    found = [plan]
    for child in plan.get("Plans", []):
        found.extend(plan_nodes(child))
    return found


async def plan_of(
    db: AsyncSession,
    statement: str,
    parameters: Any,
    *,
    seqscan_off: bool = False,
    joins_off: bool = False,
    analyze: bool = False,
) -> list[dict]:
    """The plan nodes of *statement* run with *parameters* on the test's connection, the top node first.

    With *analyze* the statement is run (``EXPLAIN ANALYZE``) and the nodes carry actual rows and loops.
    """
    connection = await db.connection()
    settings = {"enable_seqscan": "off"} if seqscan_off else {}
    if joins_off:
        settings |= {"enable_hashjoin": "off", "enable_mergejoin": "off", "enable_material": "off"}
    for setting, value in settings.items():
        await db.execute(text(f"SET LOCAL {setting} = {value}"))
    options = "ANALYZE, FORMAT JSON" if analyze else "FORMAT JSON"
    # Restored only after a plan: a failed EXPLAIN aborts the transaction, which ends its SET LOCAL
    # settings anyway, and a restore there would hide the error behind InFailedSQLTransaction.
    plan = (await connection.exec_driver_sql(f"EXPLAIN ({options}) {statement}", parameters)).scalar_one()
    for setting in settings:
        await db.execute(text(f"SET LOCAL {setting} = DEFAULT"))
    if isinstance(plan, str):
        import json

        plan = json.loads(plan)
    return plan_nodes(plan[0]["Plan"])


async def index_names(db: AsyncSession, statement: str, parameters: Any, *, seqscan_off: bool = False) -> set[str]:
    """The indexes the plan of *statement* reads."""
    nodes = await plan_of(db, statement, parameters, seqscan_off=seqscan_off)
    return {node["Index Name"] for node in nodes if "Index Name" in node}


def describe(nodes: list[dict[str, Any]]) -> str:
    """One line per plan node (type, relation or index, condition), for an assertion message."""
    lines = []
    for node in nodes:
        parts = [node.get("Node Type", "?"), node.get("Relation Name", ""), node.get("Index Name", "")]
        cond = node.get("Index Cond") or node.get("Join Filter") or node.get("Filter") or ""
        lines.append(" ".join(part for part in parts if part) + (f" [{cond}]" if cond else ""))
    return "\n".join(lines)
