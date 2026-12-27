"""``python -m bench mirror``: fill the database when it is empty, then the load runs and the plans."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from bench import env

logger = logging.getLogger("bench.mirror")

#: What the design promises: an issue of another repository is not held back longer than this by a backlog.
MAX_DELAY_S = 30.0


async def _run(links: int, deliveries: int, *, load: bool) -> dict[str, Any]:
    from bench.mirror import data, plans
    from bench.mirror import load as load_run

    engine = create_async_engine(env.DATABASE_URL, pool_size=5)
    try:
        async with engine.connect() as conn:
            migrated = await conn.scalar(text("SELECT to_regclass('public.mirrored_issues')")) is not None
            filled = migrated and await conn.scalar(text("SELECT EXISTS (SELECT 1 FROM mirrored_issues)"))
        if not filled:
            await data.generate(engine, links=links, deliveries=deliveries)
        repositories = await data.load_repositories(engine)
        result: dict[str, Any] = {"at": datetime.now(UTC).isoformat(timespec="seconds")}
        if load:
            result["load"] = await load_run.run(engine, repositories)
        async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
            await conn.exec_driver_sql("ANALYZE")
        result["statements"] = await plans.run(engine, repositories, int(datetime.now(UTC).strftime("%H%M%S")))
        async with engine.connect() as conn:
            result["rows"] = {
                table: await conn.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608 - names of ours
                for table in plans.TABLES
            }
        return result
    finally:
        await engine.dispose()


def run(*, links: int, deliveries: int, load: bool) -> dict[str, Any]:
    env.apply()
    return asyncio.run(_run(links, deliveries, load=load))


def misses(result: dict[str, Any]) -> list[str]:
    """What the run missed: sequential scans, plans that could not be taken, an issue held back too long."""
    found = []
    for plan in result["statements"]["plans"]:
        if plan["error"]:
            found.append(f"no plan ({plan['step']}): {plan['error']}")
        elif plan["seq_scans"]:
            found.append(f"sequential scan of {', '.join(plan['seq_scans'])} ({plan['step']}): {plan['sql'][:160]}")
    backlog = result.get("load", {}).get("backlog")
    if backlog:
        times = [*backlog["other_repository_to_issue_s"]["behind_each_sweep"]]
        times.append(backlog["whole_backlog_queued"]["other_repository_to_issue_s"])
        if max(times) > MAX_DELAY_S:
            found.append(f"another repository's issue took {max(times)} s behind the backlog, over {MAX_DELAY_S:.0f} s")
    return found


def summary(result: dict[str, Any]) -> str:
    lines = [f"rows: {result['rows']}"]
    if load := result.get("load"):
        for name in ("one_project", "twenty_projects"):
            burst = load[name]
            lines.append(
                f"{name}: {burst['deliveries']} deliveries, answer {burst['answer_ms']} ms,"
                f" issue {burst['to_issue_s']} s, {burst['issues_per_s']} issues/s ({load['celery_workers']} workers)"
            )
        lines += [f"backlog {name}: {value}" for name, value in load["backlog"].items()]
    statements = result["statements"]
    lines += [f"{count:>4} queries  {name}  {statements['outcomes'][name]}"
              for name, count in statements["queries"].items()]  # fmt: skip
    for plan in sorted(statements["plans"], key=lambda p: -p["rows_read"])[:25]:
        lines.append(f"{plan['ms']:>8} ms {plan['rows_read']:>8} rows  {plan['step']}: {'; '.join(plan['scans'])}")
        lines.append(f"            {plan['sql'][:200]}")
        if plan["bulk_scans"]:
            lines.append(f"            reads all of {', '.join(plan['bulk_scans'])}: it wants a large part of it")
    missed = misses(result)
    lines += [f"MISSED {miss}" for miss in missed] or ["passed"]
    return "\n".join(lines)
