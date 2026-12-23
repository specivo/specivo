"""Migration 0116 creates the meeting series tables and the foreign key from ``meetings.series_id``.

Seeded at 0115 with two meetings (no series). After the upgrade they keep
``series_id`` NULL, the four tables exist and the foreign key refuses an
unknown series. A series with a meeting, a participant, a topic and a
remembered speaker is then written; the downgrade sets the meeting's
``series_id`` and ``occurrence_at`` to NULL, keeps the meetings and drops the
tables; upgrading again gives the empty tables back.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0116_meeting_series.py"
_KEY = "MSM"
_LOGIN = "migration-0116-author"
_TABLES = {"meeting_series", "meeting_series_participants", "meeting_series_topics", "meeting_series_speakers"}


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
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration meeting series', 'msm', :key, 'msm', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0116@example.com', 'Migration author')",
        login=_LOGIN,
    )
    for number in (1, 2):
        await _execute(
            "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id)"
            " SELECT id, :number, 'Weekly sync', now(), 1, 9016000 + :number FROM projects WHERE key = :key",
            key=_KEY,
            number=number,
        )


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        " AND table_name LIKE 'meeting_series%'"
    )
    return {r[0] for r in rows}


async def _meetings() -> list[tuple]:
    return [
        tuple(r)
        for r in await _execute(
            "SELECT m.number, m.series_id, m.occurrence_at FROM meetings m JOIN projects p ON p.id = m.project_id"
            " WHERE p.key = :key ORDER BY m.number",
            key=_KEY,
        )
    ]


async def _write_series() -> None:
    await _execute(
        "INSERT INTO meeting_series (project_id, name, title, duration_minutes, dtstart, timezone, recurrence,"
        " lock_version, author_id)"
        " SELECT p.id, 'Weekly sync', 'Weekly sync', 30, '2026-12-07T03:00:00Z', 'Asia/Bangkok',"
        ' \'{"freq": "weekly", "byday": ["MO"]}\'::jsonb, 1, u.id'
        " FROM projects p, users u WHERE p.key = :key AND u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )
    series = "(SELECT s.id FROM meeting_series s JOIN projects p ON p.id = s.project_id WHERE p.key = :key)"
    await _execute(
        f"UPDATE meetings SET series_id = {series}, occurrence_at = '2026-12-07T03:00:00Z'"
        " WHERE number = 1 AND project_id = (SELECT id FROM projects WHERE key = :key)",
        key=_KEY,
    )
    await _execute(
        f"INSERT INTO meeting_series_participants (series_id, user_id) SELECT {series}, u.id FROM users u"
        " WHERE u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )
    # From 0201 on, the memory also keeps the label as first heard.
    labelled = await _execute(
        "SELECT 1 FROM information_schema.columns"
        " WHERE table_name = 'meeting_series_speakers' AND column_name = 'display_label'"
    )
    extra, value = (", display_label", ", 'Alex Kim'") if labelled else ("", "")
    await _execute(
        f"INSERT INTO meeting_series_speakers (series_id, label_normalized, user_id{extra})"
        f" SELECT {series}, 'alex kim', u.id{value} FROM users u WHERE u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )


async def test_upgrade_keeps_meetings_and_downgrade_drops_the_series() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        assert await _tables() == set()
        await _seed()
        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        assert [(n, s) for n, s, _at in await _meetings()] == [(1, None), (2, None)]

        with pytest.raises(IntegrityError):
            await _execute(
                "UPDATE meetings SET series_id = 987654321"
                " WHERE project_id = (SELECT id FROM projects WHERE key = :key)",
                key=_KEY,
            )

        await _write_series()
        rows = await _meetings()
        assert rows[0][1] is not None and rows[0][2] is not None

        _alembic("downgrade", down)
        assert await _tables() == set()
        assert await _meetings() == [(1, None, None), (2, None, None)]

        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        assert await _execute("SELECT count(*) FROM meeting_series") == [(0,)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()


async def test_deleting_a_series_keeps_its_meetings() -> None:
    await _cleanup()
    try:
        await _seed()
        await _write_series()
        await _execute(
            "DELETE FROM meeting_series WHERE project_id = (SELECT id FROM projects WHERE key = :key)", key=_KEY
        )
        assert [(n, s) for n, s, _at in await _meetings()] == [(1, None), (2, None)]
        assert await _execute("SELECT count(*) FROM meeting_series_speakers WHERE label_normalized = 'alex kim'") == [
            (0,)
        ]
    finally:
        await _cleanup()
