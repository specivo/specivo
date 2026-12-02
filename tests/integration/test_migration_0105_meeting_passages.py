"""Migration 0105 adds passages, meeting speakers and passage revisions, and the transcript columns of meetings.

Seeded at 0104 with a project and a meeting. After the upgrade the meeting is
unchanged with ``passage_sequence`` 0 and the tables take a transcript; the
constraints refuse a passage without a container, one ending before it
starts, and a duplicate number. The downgrade drops the tables and columns,
keeps the meeting and sets its ``transcript_status`` back to ``none``;
upgrading again gives the same state.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0105_meeting_passages.py"
_KEY = "MGP"
_TABLES = {"passages", "meeting_speakers", "passage_revisions"}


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


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration passages', 'mgp', :key, 'mgp', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, status, transcript_status, lock_version)"
        " SELECT id, 1, 'Kick-off', now(), 'held', 'imported', 3 FROM projects WHERE key = :key",
        key=_KEY,
    )


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT table_name FROM information_schema.tables WHERE table_name IN"
        " ('passages', 'meeting_speakers', 'passage_revisions')"
    )
    return {r[0] for r in rows}


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'meetings'"
        " AND column_name IN ('passage_sequence', 'transcript_warning_counts')"
    )
    return {r[0] for r in rows}


async def _meeting() -> tuple:
    rows = await _execute(
        "SELECT m.title, m.lock_version, m.transcript_status FROM meetings m JOIN projects p ON p.id = m.project_id"
        " WHERE p.key = :key",
        key=_KEY,
    )
    return tuple(rows[0])


async def _store_transcript() -> None:
    await _execute(
        "INSERT INTO meeting_speakers (meeting_id, label, label_normalized)"
        " SELECT m.id, 'Alex Kim', 'alex kim' FROM meetings m JOIN projects p ON p.id = m.project_id"
        " WHERE p.key = :key",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO passages"
        " (meeting_id, project_id, number, position, speaker_id, start_ms, end_ms, text, lock_version)"
        " SELECT m.id, m.project_id, 1, 1, s.id, 0, 1000, 'We ship on Friday.', 1"
        " FROM meetings m JOIN projects p ON p.id = m.project_id JOIN meeting_speakers s ON s.meeting_id = m.id"
        " WHERE p.key = :key",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO passage_revisions (meeting_id, action, details)"
        " SELECT m.id, 'import', '{\"mode\": \"replace\"}'::jsonb"
        " FROM meetings m JOIN projects p ON p.id = m.project_id"
        " WHERE p.key = :key",
        key=_KEY,
    )
    await _execute(
        "UPDATE meetings SET passage_sequence = 1, transcript_warning_counts = '{\"overlap\": 2}'::jsonb"
        " WHERE project_id = (SELECT id FROM projects WHERE key = :key)",
        key=_KEY,
    )


async def _refused(sql: str) -> None:
    with pytest.raises(IntegrityError):
        await _execute(sql, key=_KEY)


async def _assert_constraints() -> None:
    base = (
        "INSERT INTO passages (meeting_id, project_id, number, position, start_ms, end_ms, text, lock_version)"
        " SELECT {meeting}, m.project_id, {number}, 2, {start}, {end}, 'x', 1"
        " FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key"
    )
    await _refused(base.format(meeting="NULL", number=2, start=0, end=1))
    await _refused(base.format(meeting="m.id", number=2, start=5000, end=1000))
    await _refused(base.format(meeting="m.id", number=1, start=0, end=1))


async def test_upgrade_takes_a_transcript_and_the_downgrade_removes_it() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert await _tables() == set()
        assert await _columns() == set()
        await _seed()

        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        assert await _columns() == {"passage_sequence", "transcript_warning_counts"}
        assert await _meeting() == ("Kick-off", 3, "imported")
        assert (await _execute("SELECT passage_sequence FROM meetings WHERE title = 'Kick-off'"))[0][0] == 0
        await _store_transcript()
        await _assert_constraints()

        _alembic("downgrade", down)
        assert await _tables() == set()
        assert await _columns() == set()
        assert await _meeting() == ("Kick-off", 3, "none")

        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        await _store_transcript()
        rows = await _execute(
            "SELECT count(*) FROM passages p JOIN meetings m ON m.id = p.meeting_id"
            " JOIN projects pr ON pr.id = m.project_id WHERE pr.key = :key",
            key=_KEY,
        )
        assert rows[0][0] == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
