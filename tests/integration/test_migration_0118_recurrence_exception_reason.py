"""Migration 0118 adds ``recurrence_exceptions.reason`` and its check constraint.

Seeded at 0117 with a skip and an override, as real data holds them. After
the upgrade both keep a NULL reason; a skip takes a refusal code, while an
override with a reason and an unknown reason are refused. The downgrade
drops the column (the skips stay skips), and a second upgrade adds it back.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0118_recurrence_exception_reason.py"
_KEY = "MRER"
_LOGIN = "migration_0118_author"
_TRACKER = "Migration 0118 Task"


def _revisions() -> tuple[str, str]:
    source = _MIGRATION.read_text(encoding="utf-8")
    revision = re.search(r'^revision = "([^"]+)"', source, re.M)
    down = re.search(r'^down_revision = "([^"]+)"', source, re.M)
    assert revision and down
    return revision.group(1), down.group(1)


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
    # Patterns and their exceptions go with the project (ON DELETE CASCADE).
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)
    await _execute("DELETE FROM trackers WHERE name = :name", name=_TRACKER)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration exception reason', 'mrer', :key, 'mrer', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'author-0118@example.com', 'Author')",
        login=_LOGIN,
    )
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_TRACKER)
    await _execute(
        "INSERT INTO recurring_patterns (project_id, author_id, name, template_tracker_id, template_subject, freq,"
        " dtstart) SELECT p.id, u.id, 'Daily', t.id, 'Daily', 'daily', '2026-01-01T09:00:00+00:00'"
        " FROM projects p, users u, trackers t WHERE p.key = :key AND u.login = :login AND t.name = :tracker",
        key=_KEY,
        login=_LOGIN,
        tracker=_TRACKER,
    )
    for day, kind in ((1, "skip"), (2, "override")):
        await _exception(day, kind)


async def _exception(day: int, kind: str, reason: str | None = None) -> None:
    columns, values = "", ""
    if reason is not None:
        columns, values = ", reason", ", :reason"
    await _execute(
        f"INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind{columns})"
        f" SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), :kind{values}"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        day=day,
        kind=kind,
        reason=reason,
        key=_KEY,
    )


async def _reasons() -> dict[int, tuple[str, str | None]]:
    rows = await _execute(
        "SELECT extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.kind, e.reason"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _has_column() -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'recurrence_exceptions' AND column_name = 'reason'"
    )
    return bool(rows)


async def test_upgrade_keeps_saved_exceptions_and_downgrade_drops_the_reason() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        assert not await _has_column()
        await _seed()

        _alembic("upgrade", revision)
        assert await _reasons() == {1: ("skip", None), 2: ("override", None)}
        await _exception(3, "skip", "on_behalf_of_not_permitted")
        await _exception(4, "skip", "on_behalf_of_inactive")
        for day, kind, reason in ((5, "override", "on_behalf_of_not_permitted"), (6, "skip", "because")):
            with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_reason"):
                await _exception(day, kind, reason)

        _alembic("downgrade", down)
        assert not await _has_column()
        assert set((await _execute("SELECT count(*) FROM recurrence_exceptions WHERE kind = 'skip'"))[0]) >= {3}

        _alembic("upgrade", revision)
        assert await _reasons() == {1: ("skip", None), 2: ("override", None), 3: ("skip", None), 4: ("skip", None)}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
