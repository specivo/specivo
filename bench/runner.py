"""Time the scenarios as each reader, warm and cold, with their statements and plans, and write a result file.

Each call runs on its own connection inside a transaction that is rolled back
at the end (the session joins it with savepoints, so a service's ``commit``
does not end it): writes leave nothing behind. The transaction gets the
``statement_timeout`` of the scenario's request class, as a request's does.

- **Cold** is the first call after the database container restarted
  (``--cold restart``: shared buffers empty; the OS page cache of the Docker
  VM may stay warm), or after the connection pool was dropped (``discard``:
  new backends, no cached plans, buffers warm).
- **Warm** is ``--repeat`` calls after it; the targets apply to their p95,
  ``compare`` uses their median.
- The slowest statement of the last warm call is run again with
  ``EXPLAIN (ANALYZE, BUFFERS)`` (rolled back, under the class's statement
  timeout, after the vector settings the call made) and kept with the row.
- A scenario whose untimed prepare warms the caches (the deep cursor walk)
  has no cold timing.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import tomllib
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from bench import env
from bench.capture import SQL_KEEP, StatementCapture, explain, slowest
from bench.patches import QUERY_VECTOR, patch_query_vector
from bench.stats import KIND, VERSION, percentile, write_result

TARGETS_FILE = Path(__file__).resolve().parent / "targets.toml"
#: The settings a result file records, to tell the profiles apart.
_SETTINGS = (
    "server_version", "shared_buffers", "effective_cache_size", "work_mem", "maintenance_work_mem",
    "random_page_cost", "max_parallel_workers_per_gather", "jit", "statement_timeout",
)  # fmt: skip


def load_targets(path: Path = TARGETS_FILE) -> dict[str, tuple[str, int]]:
    """``scenario -> (class, p95 ms)``; a class of 0 ms has no target."""
    data = tomllib.loads(path.read_text())
    classes = {name: int(spec["ms"]) for name, spec in data["classes"].items()}
    return {scenario: (cls, classes[cls]) for scenario, cls in data["scenarios"].items()}


#: EXPLAIN ANALYZE of a statement of a class without a limit (the timeout off) still stops after this long.
_EXPLAIN_CAP_MS = 120_000


@dataclass(frozen=True, slots=True)
class Options:
    repeat: int = 10
    cold: str = "restart"
    only: list[str] = field(default_factory=list)
    readers: list[str] = field(default_factory=list)
    explain: bool = True
    explain_writes: bool = False


def _restart_database() -> None:
    subprocess.run(["docker", "restart", env.DB_CONTAINER], check=True, capture_output=True)  # noqa: S603, S607
    for _ in range(120):
        ready = subprocess.run(  # noqa: S603
            ["docker", "exec", env.DB_CONTAINER, "pg_isready", "-U", "specivo", "-d", "specivo_bench"],  # noqa: S607
            check=False,
            capture_output=True,
        )
        if ready.returncode == 0:
            return
        time.sleep(0.5)
    raise SystemExit(f"{env.DB_CONTAINER} did not come back after a restart")


class Runner:
    """One run over the chosen scenarios and readers."""

    def __init__(self, engine: AsyncEngine, fx: Any, options: Options) -> None:
        self.engine = engine
        self.fx = fx
        self.options = options
        self.capture = StatementCapture(engine)
        self.targets = load_targets()

    async def _go_cold(self) -> None:
        if self.options.cold == "restart":
            await self.engine.dispose()
            await asyncio.to_thread(_restart_database)
        if self.options.cold in {"restart", "discard"}:
            await self.engine.dispose()

    async def _reader(self, session: AsyncSession, stack: ExitStack, reader: str) -> Any:
        from specivo.models.user import User
        from specivo.services import acting_principal

        user = await session.get(User, self.fx.readers[reader])
        if user is None:
            raise LookupError(f"reader {reader} is missing")
        if user.is_service_account:
            principal = acting_principal.ActingPrincipal(
                actor_id=user.id, on_behalf_of_id=user.works_for_id, autonomous=user.works_for_id is None
            )
            stack.enter_context(acting_principal.bound(principal))
            await acting_principal.require_active_person(session, user, principal)
        return user

    async def once(self, scenario: Any, reader: str) -> tuple[float, list[Any]]:
        """One timed call: ``(ms, statements)``; everything it wrote is rolled back."""
        from specivo.core import statement_timeout
        from specivo.core.database import RequestSession

        async with self.engine.connect() as conn:
            transaction = await conn.begin()
            limit = statement_timeout.timeout_ms(scenario.request_class)
            if limit:
                await conn.exec_driver_sql(statement_timeout.set_local_sql(limit))
            session = AsyncSession(
                bind=conn,
                join_transaction_mode="create_savepoint",
                sync_session_class=RequestSession,
                expire_on_commit=False,
            )
            try:
                with ExitStack() as stack, statement_timeout.request_class(scenario.request_class):
                    user = await self._reader(session, stack, reader)
                    args = await scenario.prepare(session, self.fx, user) if scenario.prepare else {}
                    self.capture.start()
                    started = time.perf_counter()
                    await scenario.call(session, self.fx, user, args)
                    elapsed = (time.perf_counter() - started) * 1000
                    return elapsed, self.capture.stop()
            finally:
                self.capture.stop()
                await session.close()
                await transaction.rollback()

    def _row(self, scenario: Any, reader: str) -> dict[str, Any]:
        cls, target = self.targets.get(scenario.name, (None, 0))
        return {
            "name": scenario.name,
            "group": scenario.group,
            "reader": reader,
            "write": scenario.write,
            "request_class": str(scenario.request_class),
            "target_class": cls,
            "target_ms": target or None,
        }

    async def measure(self, scenario: Any, reader: str) -> dict[str, Any]:
        row = self._row(scenario, reader)
        try:
            row["cold_ms"] = None
            if scenario.cold and self.options.cold != "none":
                await self._go_cold()
                row["cold_ms"], _ = await self.once(scenario, reader)
            warm: list[float] = []
            statements: list[Any] = []
            for _ in range(self.options.repeat):
                ms, statements = await self.once(scenario, reader)
                warm.append(ms)
            row.update(self._stats(warm, statements))
            top = slowest(statements)
            if top is not None:
                row["top_statement"] = {"ms": round(top.ms, 2), "sql": top.sql[:SQL_KEEP]}
                if self.options.explain:
                    row["top_statement"]["plan"] = await self._explain(scenario, statements, top)
        except Exception as exc:  # noqa: BLE001 - a failing scenario is a result, the run goes on
            row["error"] = f"{type(exc).__name__}: {str(exc).splitlines()[0][:500] if str(exc) else ''}"
        row["passed"] = _passed(row)
        return row

    async def _explain(self, scenario: Any, statements: list[Any], top: Any) -> str:
        from specivo.core import statement_timeout

        limit = statement_timeout.timeout_ms(scenario.request_class) or _EXPLAIN_CAP_MS
        return await explain(self.engine, statements, top, timeout_ms=limit, writes=self.options.explain_writes)

    @staticmethod
    def _stats(warm: list[float], statements: list[Any]) -> dict[str, Any]:
        return {
            "warm_ms": [round(ms, 2) for ms in warm],
            "p50_ms": round(percentile(warm, 50), 2),
            "p95_ms": round(percentile(warm, 95), 2),
            "queries": sum(1 for s in statements if s.is_query),
            "statements": len(statements),
        }


def _passed(row: dict[str, Any]) -> bool | None:
    if row.get("error"):
        return False
    if not row.get("target_ms"):
        return None
    return bool(row["p95_ms"] <= row["target_ms"])


#: Embeds the chunks the app's chunker just made with the fixed vector (the generator's vectors are synthetic too).
_EMBED_NEW_CHUNKS = """
    INSERT INTO chunk_embeddings (chunk_id, model_id, project_id, embedding)
    SELECT c.id, m.id, s.project_id, CAST(:vector AS halfvec(384))
    FROM search_chunks c JOIN search_sources s ON s.id = c.source_id
    JOIN embedding_models m ON m.is_default
    WHERE NOT EXISTS (SELECT 1 FROM chunk_embeddings e WHERE e.chunk_id = c.id)"""


async def _prepare_database(engine: AsyncEngine, fx: Any) -> None:
    """pg_stat_statements on and reset; the wiki page the edit scenario changes indexed by the app's own chunker."""
    from specivo.core.database import get_session_factory
    from specivo.services.search_index_service import sync_sources

    async with engine.begin() as conn:
        await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
    async with get_session_factory()() as session:
        await sync_sources(session, [("wiki_page", fx["wiki_page"])])
        await session.commit()
    async with engine.begin() as conn:
        await conn.execute(text(_EMBED_NEW_CHUNKS), {"vector": QUERY_VECTOR})
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SELECT pg_stat_statements_reset()")


async def _timeout_checks() -> dict[str, Any]:
    """The ``statement_timeout`` a request's session gets per class, as the server reports it."""
    from specivo.core import statement_timeout
    from specivo.core.database import get_session_factory

    found: dict[str, Any] = {}
    for cls in statement_timeout.RequestClass:
        with statement_timeout.request_class(cls):
            async with get_session_factory()() as session:
                shown = await session.scalar(text("SHOW statement_timeout"))
        expected = statement_timeout.timeout_ms(cls)
        found[str(cls)] = {"expected_ms": expected, "server": shown}
    return found


async def _database_facts(engine: AsyncEngine) -> dict[str, Any]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT name, setting, unit FROM pg_settings WHERE name = ANY(:names)"), {"names": list(_SETTINGS)}
        )
        settings = {name: f"{setting}{unit or ''}" for name, setting, unit in rows}
        size = await conn.scalar(text("SELECT pg_database_size(current_database())"))
        top = await conn.execute(
            text(
                "SELECT calls, round(total_exec_time::numeric, 1), round(mean_exec_time::numeric, 2),"
                " temp_blks_written, left(query, 300) FROM pg_stat_statements"
                " ORDER BY total_exec_time DESC LIMIT 20"
            )
        )
        statements = [
            {"calls": c, "total_ms": float(t), "mean_ms": float(m), "temp_blks_written": w, "query": q}
            for c, t, m, w, q in top
        ]
    return {"settings": settings, "database_bytes": int(size or 0), "pg_stat_statements_top20": statements}


def _git_commit() -> str:
    found = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=env.REPO_ROOT,
    )
    return found.stdout.strip()


async def _run(options: Options) -> dict:
    from bench import fixtures, generate, scenarios
    from specivo.core.database import get_engine

    patch_query_vector()
    engine = get_engine()
    meta = await generate.read_meta(engine)
    async with engine.connect() as conn:
        fx = await fixtures.load(conn, meta)
    await _prepare_database(engine, fx)
    runner = Runner(engine, fx, options)
    rows: list[dict[str, Any]] = []
    started = datetime.now(UTC)
    for scenario in scenarios.select(options.only):
        for reader in scenario.readers:
            if options.readers and reader not in options.readers:
                continue
            rows.append(await runner.measure(scenario, reader))
            _progress(rows[-1])
    runner.capture.close()
    result = {
        "kind": KIND,
        "version": VERSION,
        "started_at": started.isoformat(timespec="seconds"),
        "commit": _git_commit(),
        "dataset": {k: meta.get(k) for k in ("scale", "seed", "anchor", "counts", "sizes")},
        "readers": fx.readers,
        "fixtures": fx.ids,
        "options": asdict(options),
        "statement_timeouts": await _timeout_checks(),
        "database": await _database_facts(engine),
        "scenarios": rows,
    }
    targeted = [r for r in rows if r["passed"] is not None]
    result["passed"] = all(r["passed"] for r in targeted)
    await engine.dispose()
    return result


def _progress(row: dict[str, Any]) -> None:
    if row.get("error"):
        print(f"  {row['name']:<34} {row['reader']:<7} ERROR {row['error'][:120]}", flush=True)
        return
    print(
        f"  {row['name']:<34} {row['reader']:<7} cold {_ms(row['cold_ms'])}  p50 {row['p50_ms']:>9.1f}"
        f"  p95 {row['p95_ms']:>9.1f} ms  q={row['queries']:<3} {_verdict(row)}",
        flush=True,
    )


def _ms(value: float | None) -> str:
    return f"{value:>9.1f}" if value is not None else f"{'-':>9}"


def _verdict(row: dict[str, Any]) -> str:
    if row.get("passed") is None:
        return ""
    return ("PASS" if row["passed"] else "FAIL") + f" (<= {row['target_ms']} ms)"


def run(options: Options) -> dict:
    if options.cold == "restart" and not env.uses_default_database():
        raise SystemExit(
            "--cold restart restarts the bench stack's container: with BENCH_DATABASE_URL use --cold discard"
        )
    env.apply()
    return asyncio.run(_run(options))


def write(result: dict[str, Any], path: Path) -> None:
    write_result(path, result)


def summary(result: dict[str, Any]) -> str:
    rows = result["scenarios"]
    failed = [r for r in rows if r["passed"] is False]
    lines = [f"{len(rows)} measurements, {len(failed)} failed"]
    lines += [f"  FAIL {r['name']} [{r['reader']}]: {r.get('error') or r['p95_ms']}" for r in failed]
    return "\n".join(lines)
