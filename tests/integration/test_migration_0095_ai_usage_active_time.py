"""Migration 0095 adds the measured active time of AI usage entries, and round-trips.

Existing entries read as not measured (all three columns ``NULL``). The check
constraint refuses a row with only some of the columns set, or negative
seconds, and accepts a full set, also an empty multirange. The downgrade drops
the constraint and the three columns.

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
_LOGIN = "migactive_alice"
_CONSTRAINT = "ck_ai_usage_entries_active_time"
_INSERT = (
    "INSERT INTO ai_usage_entries (user_id, reporter_user_id, source, tool_slug, model, usage_date, priced_at{extra})"
    " SELECT id, id, 'reporter', 'claude-code', 'mig-active', DATE '2026-01-15', TIMESTAMPTZ '2026-01-15'{values}"
    " FROM users WHERE login = :login"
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


async def _insert(columns: dict[str, str]) -> None:
    extra = "".join(f", {name}" for name in columns)
    values = "".join(f", {value}" for value in columns.values())
    await _execute(_INSERT.format(extra=extra, values=values), login=_LOGIN)


async def _cleanup() -> None:
    await _execute(
        "DELETE FROM ai_usage_entries WHERE user_id IN (SELECT id FROM users WHERE login = :login)", login=_LOGIN
    )
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _columns() -> list[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'ai_usage_entries' "
        "AND column_name IN ('active_seconds', 'active_spans', 'active_time_version') ORDER BY column_name"
    )
    return [row[0] for row in rows]


async def _has_constraint() -> bool:
    rows = await _execute("SELECT 1 FROM pg_constraint WHERE conname = :name", name=_CONSTRAINT)
    return bool(rows)


_SPANS = "'{[2026-01-15 08:00:00+00,2026-01-15 08:10:00+00)}'::tstzmultirange"


async def test_existing_entries_read_as_not_measured_and_the_downgrade_round_trips() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0094")
        assert await _columns() == []
        assert not await _has_constraint()
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'M')",
            login=_LOGIN,
            email=f"{_LOGIN}@example.com",
        )
        await _insert({"idempotency_key": "'mig-active-old'"})

        _alembic("upgrade", "0095")
        assert await _columns() == ["active_seconds", "active_spans", "active_time_version"]
        assert await _has_constraint()
        rows = await _execute(
            "SELECT e.active_seconds, e.active_spans, e.active_time_version FROM ai_usage_entries e "
            "JOIN users u ON u.id = e.user_id WHERE u.login = :login",
            login=_LOGIN,
        )
        assert rows == [(None, None, None)]

        _alembic("downgrade", "0094")
        assert await _columns() == []
        assert not await _has_constraint()
        [(kept,)] = await _execute(
            "SELECT count(*) FROM ai_usage_entries e JOIN users u ON u.id = e.user_id WHERE u.login = :login",
            login=_LOGIN,
        )
        assert kept == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


@pytest.mark.parametrize(
    "columns",
    [
        {"active_seconds": "60"},
        {"active_spans": _SPANS},
        {"active_time_version": "1"},
        {"active_seconds": "60", "active_spans": _SPANS},
        {"active_seconds": "60", "active_time_version": "1"},
        {"active_spans": _SPANS, "active_time_version": "1"},
        {"active_seconds": "-1", "active_spans": "'{}'::tstzmultirange", "active_time_version": "1"},
    ],
)
async def test_the_check_refuses_a_partial_or_negative_set(columns: dict[str, str]) -> None:
    await _cleanup()
    try:
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'M')",
            login=_LOGIN,
            email=f"{_LOGIN}@example.com",
        )
        with pytest.raises(IntegrityError, match=_CONSTRAINT):
            await _insert({"idempotency_key": "'mig-active-bad'", **columns})
    finally:
        await _cleanup()


async def test_the_check_accepts_a_full_set_and_an_empty_multirange() -> None:
    await _cleanup()
    try:
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'M')",
            login=_LOGIN,
            email=f"{_LOGIN}@example.com",
        )
        await _insert(
            {
                "idempotency_key": "'mig-active-full'",
                "active_seconds": "600",
                "active_spans": _SPANS,
                "active_time_version": "1",
            }
        )
        await _insert(
            {
                "idempotency_key": "'mig-active-idle'",
                "active_seconds": "0",
                "active_spans": "'{}'::tstzmultirange",
                "active_time_version": "1",
            }
        )
        rows = await _execute(
            "SELECT e.active_seconds, e.active_spans = '{}'::tstzmultirange FROM ai_usage_entries e"
            " JOIN users u ON u.id = e.user_id WHERE u.login = :login ORDER BY e.active_seconds",
            login=_LOGIN,
        )
        assert rows == [(0, True), (600, False)]
    finally:
        await _cleanup()
