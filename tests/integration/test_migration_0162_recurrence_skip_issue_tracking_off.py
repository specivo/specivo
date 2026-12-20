"""Migration 0162: a recurrence skip may record ``issue_tracking_off``; the downgrade keeps such skips without it.

Seeded at 0161: one project, one person, one daily pattern with a skip whose
reason is ``author_inactive``. At 0161 the reason ``issue_tracking_off`` is
refused; after the upgrade it is accepted. The downgrade keeps that skip
(clearing its reason, which the old check refuses) and the other unchanged.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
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
_KEY = "MRTO"
_PERSON = "migration_0162_person"
_TRACKER = "Migration 0162 Task"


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


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_PERSON)
    await _execute("DELETE FROM trackers WHERE name = :name", name=_TRACKER)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration tracking off', 'mrto', :key, 'mrto', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, :email, :login)",
        login=_PERSON,
        email=f"{_PERSON}@example.com",
    )
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_TRACKER)
    await _execute(
        "INSERT INTO recurring_patterns (project_id, author_id, name, template_tracker_id, template_subject, freq,"
        " dtstart) SELECT p.id, u.id, 'daily', t.id, 'Daily', 'daily', '2026-01-01T09:00:00+00:00'"
        " FROM projects p, users u, trackers t WHERE p.key = :key AND u.login = :login AND t.name = :tracker",
        key=_KEY,
        login=_PERSON,
        tracker=_TRACKER,
    )
    await _skip(1, "author_inactive")


async def _skip(day: int, reason: str | None) -> None:
    await _execute(
        "INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, reason)"
        " SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), 'skip', :reason"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        day=day,
        reason=reason,
        key=_KEY,
    )


async def _skips() -> dict[int, tuple[str, str | None]]:
    rows = await _execute(
        "SELECT extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.kind, e.reason"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def test_issue_tracking_off_is_a_skip_reason_and_the_downgrade_keeps_the_skip() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0161")
        await _seed()
        with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_reason"):
            await _skip(2, "issue_tracking_off")

        _alembic("upgrade", "0162")
        await _skip(2, "issue_tracking_off")
        assert await _skips() == {1: ("skip", "author_inactive"), 2: ("skip", "issue_tracking_off")}

        _alembic("downgrade", "0161")
        assert await _skips() == {1: ("skip", "author_inactive"), 2: ("skip", None)}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_a_template_status_refusal_survives_downgrade_as_a_skip() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0164")
        _alembic("downgrade", "-1")
        await _seed()
        await _skip(2, "issue_tracking_off")
        with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_reason"):
            await _skip(3, "template_status_not_allowed")

        _alembic("upgrade", "0164")
        await _skip(3, "template_status_not_allowed")
        assert (await _skips())[3] == ("skip", "template_status_not_allowed")

        _alembic("downgrade", "-1")
        assert await _skips() == {
            1: ("skip", "author_inactive"),
            2: ("skip", "issue_tracking_off"),
            3: ("skip", None),
        }
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
