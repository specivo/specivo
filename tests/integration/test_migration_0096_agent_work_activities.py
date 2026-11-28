"""Migration 0096 creates ``agent_work_activities``, and round-trips.

The table cascades with its anchor usage entry, refuses a second row with the
same key for one user, an unknown level or thread kind, and negative or
inconsistent counters. The downgrade drops it and leaves usage entries alone.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. Rows it inserts are committed for real
(Alembic runs on its own connection) and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOGIN = "migactivity_alice"
_ENTRY = (
    "INSERT INTO ai_usage_entries (user_id, reporter_user_id, source, tool_slug, model, usage_date, priced_at,"
    " idempotency_key, external_session_id)"
    " SELECT id, id, 'reporter', 'claude-code', 'mig-activity', DATE '2026-01-15', TIMESTAMPTZ '2026-01-15',"
    " :key, 'mig-session' FROM users WHERE login = :login RETURNING id"
)
_ACTIVITY = (
    "INSERT INTO agent_work_activities (user_id, reporter_user_id, idempotency_key, usage_entry_id, tool_slug,"
    " external_session_id, usage_date, level, activity_version{extra})"
    " SELECT u.id, u.id, :key, :entry, 'claude-code', 'mig-session', DATE '2026-01-15', :level, 1{values}"
    " FROM users u WHERE u.login = :login"
)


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


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _table_exists() -> bool:
    rows = await _execute("SELECT to_regclass('public.agent_work_activities') IS NOT NULL")
    return bool(rows[0][0])


async def _user() -> None:
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'M')",
        login=_LOGIN,
        email=f"{_LOGIN}@example.com",
    )


async def _entry(key: str) -> int:
    [(entry_id,)] = await _execute(_ENTRY, key=key, login=_LOGIN)
    return int(entry_id)


async def _activity(key: str, entry_id: int, level: str = "counts", **columns: str) -> None:
    extra = "".join(f", {name}" for name in columns)
    values = "".join(f", {value}" for value in columns.values())
    await _execute(_ACTIVITY.format(extra=extra, values=values), key=key, entry=entry_id, level=level, login=_LOGIN)


async def _cleanup() -> None:
    if await _table_exists():
        await _execute(
            "DELETE FROM agent_work_activities WHERE user_id IN (SELECT id FROM users WHERE login = :login)",
            login=_LOGIN,
        )
    await _execute(
        "DELETE FROM ai_usage_entries WHERE user_id IN (SELECT id FROM users WHERE login = :login)", login=_LOGIN
    )
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def test_the_table_is_created_and_dropped_and_usage_entries_stay() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0095")
        assert not await _table_exists()
        await _user()
        await _entry("mig-act-old")

        _alembic("upgrade", "0096")
        assert await _table_exists()
        columns = await _execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'agent_work_activities'"
        )
        names = {row[0] for row in columns}
        assert {"usage_entry_id", "categories", "timeline", "details", "level", "revision"} <= names
        assert not names & {"project_id", "issue_id"}
        indexes = await _execute("SELECT indexname FROM pg_indexes WHERE tablename = 'agent_work_activities'")
        assert "ix_agent_work_activities_usage_entry_id" in {row[0] for row in indexes}

        _alembic("downgrade", "0095")
        assert not await _table_exists()
        [(kept,)] = await _execute(
            "SELECT count(*) FROM ai_usage_entries e JOIN users u ON u.id = e.user_id WHERE u.login = :login",
            login=_LOGIN,
        )
        assert kept == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_rows_cascade_with_their_anchor_and_take_defaults() -> None:
    await _cleanup()
    try:
        await _user()
        entry_id = await _entry("mig-act-anchor")
        await _activity("mig-act-1", entry_id)
        await _activity("mig-act-2", entry_id, level="names")
        rows = await _execute(
            "SELECT thread_kind, files_changed, categories, timeline, details, revision FROM agent_work_activities"
            " WHERE usage_entry_id = :entry ORDER BY idempotency_key",
            entry=entry_id,
        )
        assert rows[0] == ("main", 0, {}, [], {}, 1)
        await _execute("DELETE FROM ai_usage_entries WHERE id = :entry", entry=entry_id)
        [(left,)] = await _execute(
            "SELECT count(*) FROM agent_work_activities WHERE usage_entry_id = :entry", entry=entry_id
        )
        assert left == 0
    finally:
        await _cleanup()


@pytest.mark.parametrize(
    ("level", "columns", "constraint"),
    [
        ("everything", {}, "ck_agent_work_activities_level"),
        ("counts", {"thread_kind": "'child'"}, "ck_agent_work_activities_thread_kind"),
        ("counts", {"files_changed": "-1"}, "ck_agent_work_activities_counters"),
        ("counts", {"test_runs": "1", "test_runs_failed": "2"}, "ck_agent_work_activities_counters"),
        ("counts", {"revision": "0"}, "ck_agent_work_activities_revision"),
    ],
)
async def test_the_checks_refuse_bad_rows(level: str, columns: dict[str, str], constraint: str) -> None:
    await _cleanup()
    try:
        await _user()
        entry_id = await _entry("mig-act-check")
        with pytest.raises(IntegrityError, match=constraint):
            await _activity("mig-act-bad", entry_id, level=level, **columns)
    finally:
        await _cleanup()


async def test_one_key_per_user() -> None:
    await _cleanup()
    try:
        await _user()
        entry_id = await _entry("mig-act-unique")
        await _activity("mig-act-same", entry_id)
        with pytest.raises(IntegrityError, match="uq_agent_work_activities_user_key"):
            await _activity("mig-act-same", entry_id)
    finally:
        await _cleanup()
