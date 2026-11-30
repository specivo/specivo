"""Migration 0098: the agent sessions read model tables and the two source indexes, up and down.

Runs Alembic in a subprocess against the test database, on a database that
holds an agent session and its "connection only" row, so it changes
the schema every test shares and is marked ``serial``. The upgrade always ends
at head, even when an assertion fails half-way, and the committed rows are
removed afterwards. Marking an index invalid writes ``pg_index``, which needs
the superuser the test database runs as.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TABLES = ("agent_session_marks", "agent_work_sessions", "agent_work_session_connections", "agent_work_session_issues")
_SOURCE_INDEXES = ("ix_ai_usage_entries_user_session", "ix_agent_work_activities_user_session")


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _run(sql: str, params: dict | None = None, *, scalar: bool = False) -> object:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            if scalar:
                return await conn.scalar(text(sql), params or {})
            await conn.execute(text(sql), params or {})
            return None
    finally:
        await engine.dispose()


async def _tables() -> set[str]:
    rows = await _run(
        "SELECT string_agg(tablename, ',') FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(:names)",
        {"names": list(_TABLES)},
        scalar=True,
    )
    return set(str(rows).split(",")) if rows else set()


async def _valid_indexes() -> set[str]:
    rows = await _run(
        "SELECT string_agg(c.relname, ',') FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = ANY(:names) AND i.indisvalid",
        {"names": list(_SOURCE_INDEXES)},
        scalar=True,
    )
    return set(str(rows).split(",")) if rows else set()


async def _seed() -> int:
    """Commit an account with a key, a window and the window's row; return the window id."""
    await _run(
        """
        WITH u AS (
            INSERT INTO users (login, email, display_name, status, is_admin, is_service_account,
                               must_change_password)
            VALUES ('m98_bot', 'm98_bot@example.invalid', 'M98', 'active', false, true, false) RETURNING id
        ), k AS (
            INSERT INTO api_keys (user_id, name, key_prefix, key_hash)
            SELECT id, 'm98-key', 'spv_m98', 'm98-hash' FROM u RETURNING id, user_id
        )
        INSERT INTO agent_sessions (api_key_id, user_id, client_type, client_kind, connection_hash)
        SELECT id, user_id, 'mcp', 'agent', repeat('9', 64) FROM k
        """
    )
    window_id = await _run(
        "SELECT s.id FROM agent_sessions s JOIN users u ON u.id = s.user_id WHERE u.login = 'm98_bot'", scalar=True
    )
    await _run(
        """
        WITH n AS (SELECT nextval('agent_work_sessions_id_seq') AS id)
        INSERT INTO agent_work_sessions (id, root_id, user_id, origin_session_id, identity, started_at,
                                         last_activity_at, tree_last_activity_at, projection_version)
        SELECT n.id, n.id, s.user_id, s.id, 'connection', now(), now(), now(), 1
          FROM n, agent_sessions s WHERE s.id = :id
        """,
        {"id": window_id},
    )
    assert isinstance(window_id, int)
    return window_id


async def _cleanup() -> None:
    await _run("DELETE FROM users WHERE login = 'm98_bot'")


async def test_downgrade_drops_the_read_model_and_upgrade_builds_it_again() -> None:
    assert str(await _run("SELECT version_num FROM alembic_version", scalar=True)) >= "0098"
    try:
        window_id = await _seed()
        assert await _tables() == set(_TABLES)
        assert await _valid_indexes() == set(_SOURCE_INDEXES)

        _alembic("downgrade", "0097")
        assert await _run("SELECT version_num FROM alembic_version", scalar=True) == "0097"
        assert await _tables() == set()
        assert await _valid_indexes() == set()
        # The windows themselves are untouched.
        assert await _run("SELECT count(*) FROM agent_sessions WHERE id = :id", {"id": window_id}, scalar=True) == 1

        _alembic("upgrade", "head")
        assert await _tables() == set(_TABLES)
        assert await _valid_indexes() == set(_SOURCE_INDEXES)
        assert await _run("SELECT count(*) FROM agent_sessions WHERE id = :id", {"id": window_id}, scalar=True) == 1
        # Nothing is backfilled by the migration.
        assert await _run("SELECT count(*) FROM agent_work_sessions", scalar=True) == 0
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_upgrade_replaces_an_invalid_source_index() -> None:
    try:
        _alembic("downgrade", "0097")
        # What an interrupted CREATE INDEX CONCURRENTLY leaves behind.
        await _run("CREATE INDEX ix_ai_usage_entries_user_session ON ai_usage_entries (user_id)")
        await _run(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass('ix_ai_usage_entries_user_session')"
        )

        _alembic("upgrade", "head")
        assert await _valid_indexes() == set(_SOURCE_INDEXES)
        definition = str(
            await _run("SELECT pg_get_indexdef(to_regclass('ix_ai_usage_entries_user_session'))", scalar=True)
        )
        assert "(user_id, external_session_id) WHERE (external_session_id IS NOT NULL)" in definition
    finally:
        _alembic("upgrade", "head")
