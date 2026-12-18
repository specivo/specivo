"""Load a synthetic dataset into a freshly migrated, seeded bench database, then verify and analyse it.

The rows are made in SQL (:mod:`bench.generate_sql`); the derived data the
release's triggers and checks guard is either written by the triggers as the
rows load (audit ``issue_ids``, AI usage deltas, search vectors, current wiki
versions) or computed and verified by the application's own commands
afterwards:

- issue trees: ``specivo.cli.issue_trees --fix --all`` numbers the nested
  sets from ``parent_id``, then the check must pass;
- AI usage rollup: ``specivo.cli.ai_usage_rollup --compact``, then the check;
- the agent sessions read model: ``specivo.cli.rebuild_agent_sessions --apply``;
- search chunk hashes and audit ``issue_ids`` are checked with SQL.

The run ends with ``VACUUM (ANALYZE)`` and stores what it made in
``bench_gen.meta`` (scale, seed, anchor day, row counts, the reader ids), which
the runner reads.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from bench import env, generate_sql
from bench.scale import BROAD_MEMBERS, CUSTOM_ROLES, GROUPS, Sizes, sizes_for
from bench.vocabulary import WORDS

logger = logging.getLogger("bench.generate")

#: The project the generator makes largest: the first one (``P1``, id 1 in ``generate_sql``), with the big trees,
#: the hubs and the epic. ``verify`` checks it is the largest; the runner reads it from the metadata.
MAIN_PROJECT = 1
#: Fixed people the runner reads as (numbers among the generated people, 1-based).
ADMIN_PERSON = 1
BROAD_FIRST = 6
MEMBER_PERSON = 100
ASSIGNEE_HUB = 30
#: Share of the audit rows that are agent tool calls, and of the AI usage entries reported by agents.
AGENT_AUDIT_SHARE = 0.3
AGENT_USAGE_SHARE = 0.1
#: People who log AI usage themselves (the heavy users; the rest only through agents or not at all).
AI_PEOPLE = 300
#: The person whose login is changed after the audit rows are written: ``user<N>`` becomes a former login.
RENAMED_PERSON = 4000
#: Audit rows per agent connection window the generator aims at.
ROWS_PER_WINDOW = 150
#: Password of every generated person (the hash is made once with the application's hasher).
BENCH_PASSWORD = "bench-password-1"  # noqa: S105

_COUNTED = (
    "users", "projects", "members", "member_roles", "roles", "issues", "journals", "journal_details", "wiki_pages",
    "wiki_contents", "search_sources", "search_chunks", "chunk_embeddings", "entity_vectors", "entity_links",
    "entity_suggestions", "agent_sessions", "agent_work_sessions", "security_audit_logs", "ai_usage_entries",
    "ai_usage_daily", "tag_links",
)  # fmt: skip


@dataclass(slots=True)
class Plan:
    """What one generation run makes: the sizes, the numbers the SQL needs, and the readers."""

    sizes: Sizes
    seed: int
    anchor: date
    params: dict[str, int | float] = field(default_factory=dict)
    readers: dict[str, int] = field(default_factory=dict)


def plan_for(fraction: Fraction, seed: int, anchor: date, *, user_base: int, role_base: int, model_id: int) -> Plan:
    """The generation plan at *fraction* of the baseline (pure: no database)."""
    sizes = sizes_for(fraction)
    agent_base = user_base + sizes.people
    agent_audit = int(sizes.audit_rows * AGENT_AUDIT_SHARE)
    per_agent = min(2_000, max(5, math.ceil(agent_audit / sizes.service_accounts / ROWS_PER_WINDOW)))
    anchor_epoch = int(datetime(anchor.year, anchor.month, anchor.day, tzinfo=UTC).timestamp())
    params: dict[str, int | float] = {
        "seed": seed,
        "anchor": anchor_epoch,
        "vocab": len(WORDS),
        "user_base": user_base,
        "agent_base": agent_base,
        "role_base": role_base,
        "model_id": model_id,
        "dimensions": 384,
        "people": sizes.people,
        "admins": sizes.admins,
        "service_accounts": sizes.service_accounts,
        "projects": sizes.projects,
        "custom_roles": CUSTOM_ROLES,
        "groups": GROUPS,
        "admin_person": ADMIN_PERSON,
        "member_person": MEMBER_PERSON,
        "broad_person": BROAD_FIRST,
        "broad_first": BROAD_FIRST,
        "broad_last": BROAD_FIRST + BROAD_MEMBERS - 1,
        "broad_projects": 125,
        "assignee_hub": ASSIGNEE_HUB,
        "issues": sizes.issues,
        "epic_children": sizes.epic_children,
        "tree_nodes": sizes.tree_nodes,
        "tree_root": sizes.epic_children + 2,
        "journals": sizes.journals,
        "comment_share": round(sizes.comments / sizes.journals, 4),
        "journal_details": sizes.journal_details,
        "wiki_pages": sizes.wiki_pages,
        "wiki_versions": sizes.wiki_versions,
        "entity_links": sizes.entity_links,
        "sessions_per_agent": per_agent,
        "agent_windows": per_agent * sizes.service_accounts,
        "agent_audit_rows": agent_audit,
        "people_audit_rows": sizes.audit_rows - agent_audit,
        "ai_usage_entries": sizes.ai_usage_entries,
        "agent_usage_share": AGENT_USAGE_SHARE,
        "ai_people": AI_PEOPLE,
        "renamed_person": RENAMED_PERSON,
    }
    readers = {
        "admin": user_base + ADMIN_PERSON,
        "member": user_base + MEMBER_PERSON,
        "broad": user_base + BROAD_FIRST,
        "agent": agent_base + 1,
    }
    return Plan(sizes=sizes, seed=seed, anchor=anchor, params=params, readers=readers)


# ---------------------------------------------------------------------------
# Running the steps
# ---------------------------------------------------------------------------


async def _run(conn: AsyncConnection, statements: list[str], params: dict[str, int | float]) -> None:
    for template in statements:
        await conn.exec_driver_sql(generate_sql.fill(template, params))


async def _step(engine: AsyncEngine, name: str, statements: list[str], params: dict[str, int | float]) -> float:
    started = time.monotonic()
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL synchronous_commit = off")
        await _run(conn, statements, params)
    elapsed = time.monotonic() - started
    logger.info("%-16s %7.1f s", name, elapsed)
    return elapsed


def _app_command(*args: str) -> None:
    """Run a ``specivo`` command (``python -m ...``) against the bench database; fail when it fails."""
    logger.info("running %s", " ".join(args))
    result = subprocess.run(  # noqa: S603
        [sys.executable, *args], env=env.child_environment(), cwd=env.work_dir(), check=False
    )
    if result.returncode != 0:
        raise SystemExit(f"{' '.join(args)} failed with exit status {result.returncode}")


def free_disk_bytes() -> int | None:
    """Free bytes where the bench database keeps its data (inside the Docker VM), or None when unknown."""
    found = subprocess.run(  # noqa: S603
        ["docker", "exec", env.DB_CONTAINER, "df", "-Pk", "/var/lib/postgresql"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    lines = found.stdout.strip().splitlines()
    if found.returncode != 0 or len(lines) < 2:
        return None
    return int(lines[-1].split()[3]) * 1024


def _alembic_ini() -> Path:
    """The repository's ``alembic.ini`` with an absolute script location, for a run outside the repository."""
    source = (env.REPO_ROOT / "alembic.ini").read_text()
    copied = env.work_dir() / "alembic.ini"
    copied.write_text(source.replace("script_location = alembic", f"script_location = {env.REPO_ROOT / 'alembic'}", 1))
    return copied


def migrate_and_seed() -> None:
    """``alembic upgrade head`` and the seed command, as an install runs them."""
    _app_command("-m", "alembic", "-c", str(_alembic_ini()), "upgrade", "head")
    _app_command("-m", "specivo.cli.seed")


async def _check_fresh(conn: AsyncConnection) -> None:
    """Refuse a database that already has data: the bench only migrates and fills an empty one."""
    if await conn.scalar(text("SELECT to_regclass('public.projects')")) is None:
        return
    if await conn.scalar(text("SELECT EXISTS (SELECT 1 FROM projects)")):
        raise SystemExit("the bench database already holds projects: run `make bench-reset` or `make bench-down` first")


async def _bases(conn: AsyncConnection) -> tuple[int, int, int]:
    user_base = int(await conn.scalar(text("SELECT coalesce(max(id), 0) FROM users")) or 0)
    role_base = int(await conn.scalar(text("SELECT coalesce(max(id), 0) FROM roles")) or 0)
    row = (await conn.execute(text("SELECT id, dimensions FROM embedding_models WHERE is_default"))).first()
    if row is None or row.dimensions != 384:
        raise SystemExit("the default embedding model must be the 384-d local one (run the seed command)")
    return user_base, role_base, int(row.id)


async def _hnsw_indexes(conn: AsyncConnection, model_id: int) -> list[tuple[str, str]]:
    """``(name, definition)`` of the HNSW indexes of the model's vector partitions."""
    rows = await conn.execute(
        text(
            "SELECT quote_ident(n.nspname) || '.' || quote_ident(x.relname), pg_get_indexdef(i.indexrelid)"
            " FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid JOIN pg_class x ON x.oid = i.indexrelid"
            " JOIN pg_namespace n ON n.oid = x.relnamespace JOIN pg_am a ON a.oid = x.relam"
            " WHERE a.amname = 'hnsw' AND t.relname IN (:chunks, :entities)"
        ),
        {"chunks": f"chunk_embeddings_m{model_id}", "entities": f"entity_vectors_m{model_id}"},
    )
    return [(str(name), str(definition)) for name, definition in rows]


async def _load_vectors(engine: AsyncEngine, plan: Plan) -> float:
    """Load the vectors without their HNSW indexes, then build the indexes again from their own definitions."""
    started = time.monotonic()
    model_id = int(plan.params["model_id"])
    async with engine.begin() as conn:
        indexes = await _hnsw_indexes(conn, model_id)
        for name, _definition in indexes:
            # *name* comes from quote_ident() in _hnsw_indexes.
            await conn.exec_driver_sql(f"DROP INDEX {name}")
        await _run(conn, generate_sql.VECTOR_TABLES, plan.params)
        await _run(conn, generate_sql.VECTORS, plan.params)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SET LOCAL maintenance_work_mem = '1GB'")
        await conn.exec_driver_sql("SET LOCAL max_parallel_maintenance_workers = 0")
        for _name, definition in indexes:
            await conn.exec_driver_sql(definition)
    elapsed = time.monotonic() - started
    logger.info("%-16s %7.1f s (%d HNSW indexes rebuilt)", "vectors", elapsed, len(indexes))
    return elapsed


async def _audit_partitions(plan: Plan) -> None:
    """The monthly audit partitions of the twelve months before the anchor and the next one, by the app's code."""
    from specivo.core import partitioning
    from specivo.core.database import get_session_factory
    from specivo.tasks.partition_management import AUDIT_LOG, _add_months

    months = [_add_months(plan.anchor, -offset) for offset in range(-1, 13)]
    async with get_session_factory()() as session:
        created = await partitioning.ensure(session, AUDIT_LOG, months)
        await session.commit()
    logger.info("audit partitions: %d created", len(created))


async def _people(engine: AsyncEngine, plan: Plan) -> float:
    from specivo.services.auth_utils import hash_password

    started = time.monotonic()
    async with engine.begin() as conn:
        await conn.execute(
            text(generate_sql.fill(generate_sql.PEOPLE[0], plan.params)),
            {"password_hash": hash_password(BENCH_PASSWORD)},
        )
        await _run(conn, generate_sql.PEOPLE[1:], plan.params)
    elapsed = time.monotonic() - started
    logger.info("%-16s %7.1f s", "people", elapsed)
    return elapsed


async def _set_sequences(conn: AsyncConnection) -> None:
    for table in generate_sql.SEQUENCED:
        await conn.exec_driver_sql(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT coalesce(max(id), 1) FROM {table}))"  # noqa: S608
        )


async def verify(engine: AsyncEngine) -> dict[str, int]:
    """The SQL checks of the derived data; raises when one fails. Returns the counts it looked at."""
    checks = {
        "audit rows without issue_ids": "SELECT count(*) FROM security_audit_logs WHERE issue_ids IS NULL",
        "chunks with a wrong hash": "SELECT count(*) FROM search_chunks"
        " WHERE content_hash IS DISTINCT FROM sha256(convert_to(content, 'UTF8'))",
        "chunks without an embedding": "SELECT count(*) FROM search_chunks c"
        " WHERE NOT EXISTS (SELECT 1 FROM chunk_embeddings e WHERE e.chunk_id = c.id)",
        "pending rollup deltas": "SELECT count(*) FROM ai_usage_daily_delta",
        "main project not the largest": "SELECT count(*) FROM (SELECT project_id FROM issues GROUP BY 1"
        " ORDER BY count(*) DESC LIMIT 1) t WHERE project_id <> (SELECT min(id) FROM projects)",
    }
    found: dict[str, int] = {}
    async with engine.connect() as conn:
        for label, sql in checks.items():
            found[label] = int(await conn.scalar(text(sql)) or 0)
    bad = {label: count for label, count in found.items() if count}
    if bad:
        raise SystemExit(f"dataset checks failed: {bad}")
    return found


async def counts(engine: AsyncEngine) -> dict[str, int]:
    async with engine.connect() as conn:
        return {
            table: int(await conn.scalar(text(f"SELECT count(*) FROM {table}")) or 0)  # noqa: S608
            for table in _COUNTED
        }


async def _store_meta(engine: AsyncEngine, meta: dict[str, Any]) -> None:
    async with engine.begin() as conn:
        for key, value in meta.items():
            await conn.execute(
                text(
                    "INSERT INTO bench_gen.meta (key, value) VALUES (:key, CAST(:value AS jsonb))"
                    " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
                ),
                {"key": key, "value": json.dumps(value, default=str)},
            )


async def read_meta(engine: AsyncEngine) -> dict[str, Any]:
    async with engine.connect() as conn:
        if await conn.scalar(text("SELECT to_regclass('bench_gen.meta')")) is None:
            return {}
        rows = await conn.execute(text("SELECT key, value FROM bench_gen.meta"))
        return {str(key): value for key, value in rows}


async def generate(fraction: Fraction, seed: int, anchor: date) -> dict[str, Any]:
    """Generate the dataset at *fraction* into the bench database (migrated and seeded first)."""
    env.apply()
    engine = create_async_engine(env.DATABASE_URL, pool_size=2)
    async with engine.connect() as conn:
        await _check_fresh(conn)
    migrate_and_seed()
    timings: dict[str, float] = {}
    try:
        async with engine.begin() as conn:
            user_base, role_base, model_id = await _bases(conn)
            await _run(conn, ["CREATE SCHEMA IF NOT EXISTS bench_gen"], {})
        plan = plan_for(fraction, seed, anchor, user_base=user_base, role_base=role_base, model_id=model_id)
        logger.info("scale %s: %s", plan.sizes.scale, plan.sizes.as_dict())
        async with engine.begin() as conn:
            await _run(conn, generate_sql.HELPERS, plan.params)
            await conn.execute(text("INSERT INTO bench_gen.vocab (words) VALUES (:words)"), {"words": list(WORDS)})
        timings["people"] = await _people(engine, plan)
        for name, statements in (
            ("projects", generate_sql.PROJECTS),
            ("members", generate_sql.MEMBERS),
            ("issues", generate_sql.ISSUES),
            ("journals", generate_sql.JOURNALS),
            ("wiki", generate_sql.WIKI),
            ("search", generate_sql.SEARCH),
        ):
            timings[name] = await _step(engine, name, statements, plan.params)
        timings["vectors"] = await _load_vectors(engine, plan)
        timings["links"] = await _step(engine, "links", generate_sql.LINKS, plan.params)
        timings["agent_sessions"] = await _step(engine, "agent_sessions", generate_sql.AGENT_SESSIONS, plan.params)
        await _audit_partitions(plan)
        timings["audit"] = await _step(engine, "audit", generate_sql.AUDIT, plan.params)
        timings["ai_usage"] = await _step(engine, "ai_usage", generate_sql.AI_USAGE, plan.params)
        async with engine.begin() as conn:
            await _set_sequences(conn)
            await _run(conn, generate_sql.DROP_HELPERS, {})
        started = time.monotonic()
        _app_command("-m", "specivo.cli.issue_trees", "--fix", "--all")
        _app_command("-m", "specivo.cli.issue_trees")
        _app_command("-m", "specivo.cli.ai_usage_rollup", "--compact")
        _app_command("-m", "specivo.cli.ai_usage_rollup")
        _app_command("-m", "specivo.cli.rebuild_agent_sessions", "--apply")
        timings["derived"] = time.monotonic() - started
        started = time.monotonic()
        autocommit = engine.execution_options(isolation_level="AUTOCOMMIT")
        async with autocommit.connect() as conn:
            await conn.exec_driver_sql("VACUUM (ANALYZE)")
        timings["vacuum_analyze"] = time.monotonic() - started
        checks = await verify(engine)
        meta: dict[str, Any] = {
            "scale": plan.sizes.scale,
            "seed": seed,
            "anchor": anchor.isoformat(),
            "sizes": plan.sizes.as_dict(),
            "readers": plan.readers,
            "counts": await counts(engine),
            "timings_s": {k: round(v, 1) for k, v in timings.items()},
            "checks": checks,
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "renamed": {"former_login": f"user{RENAMED_PERSON}"},
            # Where the planned structures are, so the runner looks them up exactly.
            "main_project": {
                "id": MAIN_PROJECT,
                "epic_sequence": 1,
                "tree_root_sequence": int(plan.params["tree_root"]),
            },
        }
        await _store_meta(engine, meta)
        return meta
    finally:
        await engine.dispose()


def run(fraction: Fraction, seed: int, anchor: date) -> dict[str, Any]:
    return asyncio.run(generate(fraction, seed, anchor))
