"""Migration 0110 adds the media metadata columns of meetings; existing recordings become ``pending``.

Seeded at 0109 with a meeting holding an uploaded recording and one without.
After the upgrade the first is ``pending`` (the hourly sweep probes it), the
second has no status, and the constraints refuse unknown values and a
negative duration. The downgrade drops the columns and keeps the meetings and
the recording's attachment; upgrading again gives the same state.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0110_meeting_media_probe.py"
_KEY = "MPM"
_LOGIN = "migration-0110-author"
_COLUMNS = {"media_probe_status", "media_duration_ms", "media_probe", "media_playable"}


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
    await _execute("DELETE FROM attachments WHERE disk_filename = 'mig-0110.mp3'")
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration media probe', 'mpm', :key, 'mpm', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0110@example.com', 'Migration author')",
        login=_LOGIN,
    )
    for number, title in ((1, "With recording"), (2, "Without recording")):
        await _execute(
            "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id)"
            " SELECT id, :number, :title, now(), 1, 9011000 + :number FROM projects WHERE key = :key",
            key=_KEY,
            number=number,
            title=title,
        )
    await _execute(
        "INSERT INTO attachments (container_type, container_id, filename, disk_filename, filesize, author_id,"
        " content_type)"
        " SELECT 'Meeting', m.id, 'call.mp3', 'mig-0110.mp3', 1234, u.id, 'audio/mpeg'"
        " FROM meetings m JOIN projects p ON p.id = m.project_id, users u"
        " WHERE p.key = :key AND m.number = 1 AND u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )
    await _execute(
        "UPDATE meetings SET media_attachment_id = (SELECT id FROM attachments WHERE disk_filename = 'mig-0110.mp3')"
        " WHERE number = 1 AND project_id = (SELECT id FROM projects WHERE key = :key)",
        key=_KEY,
    )


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'meetings'"
        " AND column_name LIKE 'media_%'"
    )
    return {r[0] for r in rows} & _COLUMNS


async def _statuses() -> list[tuple]:
    return [
        tuple(r)
        for r in await _execute(
            "SELECT m.number, m.media_probe_status, m.media_attachment_id IS NOT NULL, m.lock_version"
            " FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key ORDER BY m.number",
            key=_KEY,
        )
    ]


async def _assert_constraints() -> None:
    where = " WHERE number = 1 AND project_id = (SELECT id FROM projects WHERE key = :key)"
    for assignment in ("media_probe_status = 'done'", "media_playable = 'maybe'", "media_duration_ms = -1"):
        with pytest.raises(IntegrityError):
            await _execute(f"UPDATE meetings SET {assignment}{where}", key=_KEY)
    await _execute(
        "UPDATE meetings SET media_probe_status = 'ok', media_playable = 'yes', media_duration_ms = 60000,"
        ' media_probe = \'{"container": "mp3", "streams": []}\'::jsonb' + where,
        key=_KEY,
    )


async def test_upgrade_marks_existing_recordings_pending_and_the_downgrade_drops_the_columns() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert await _columns() == set()
        await _seed()

        _alembic("upgrade", revision)
        assert await _columns() == _COLUMNS
        assert await _statuses() == [(1, "pending", True, 1), (2, None, False, 1)]
        await _assert_constraints()

        _alembic("downgrade", down)
        assert await _columns() == set()
        rows = await _execute("SELECT count(*) FROM attachments WHERE disk_filename = 'mig-0110.mp3'")
        assert rows[0][0] == 1

        _alembic("upgrade", revision)
        assert await _statuses() == [(1, "pending", True, 1), (2, None, False, 1)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
