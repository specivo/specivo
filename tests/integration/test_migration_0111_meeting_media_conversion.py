"""Migration 0111 adds the conversion columns of meetings; existing recordings keep a null status for the sweep.

Seeded at 0110 with a meeting holding an uploaded recording and one without.
After the upgrade both have no conversion status (the hourly sweep converts
the first while conversion is on), the constraint refuses an unknown status,
and a converted recording can be recorded. The downgrade keeps the meetings
and their attachments; a meeting whose upload was purged gets its audio copy
as its recording. Upgrading again works on the downgraded data.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0111_meeting_media_conversion.py"
_KEY = "MCM"
_LOGIN = "migration-0111-author"
_COLUMNS = {
    "media_audio_attachment_id",
    "media_conversion_status",
    "media_conversion",
    "media_converted_at",
    "media_original_purged_at",
}
_WHERE = " WHERE number = :number AND project_id = (SELECT id FROM projects WHERE key = :key)"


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
    await _execute("DELETE FROM attachments WHERE disk_filename LIKE 'mig-0111%'")
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _attachment(name: str, number: int, content_type: str) -> None:
    await _execute(
        "INSERT INTO attachments (container_type, container_id, filename, disk_filename, filesize, author_id,"
        " content_type)"
        " SELECT 'Meeting', m.id, :name, :name, 1234, u.id, :content_type"
        " FROM meetings m JOIN projects p ON p.id = m.project_id, users u"
        " WHERE p.key = :key AND m.number = :number AND u.login = :login",
        key=_KEY,
        login=_LOGIN,
        name=name,
        number=number,
        content_type=content_type,
    )


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration media conversion', 'mcm', :key, 'mcm', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0111@example.com', 'Migration author')",
        login=_LOGIN,
    )
    for number, title in ((1, "With recording"), (2, "Without recording")):
        await _execute(
            "INSERT INTO meetings (project_id, number, title, starts_at, lock_version)"
            " SELECT id, :number, :title, now(), 1 FROM projects WHERE key = :key",
            key=_KEY,
            number=number,
            title=title,
        )
    await _attachment("mig-0111-call.mp3", 1, "audio/mpeg")
    await _execute(
        "UPDATE meetings SET media_attachment_id = (SELECT id FROM attachments WHERE disk_filename = :name)" + _WHERE,
        key=_KEY,
        number=1,
        name="mig-0111-call.mp3",
    )


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'meetings'"
        " AND column_name LIKE 'media_%'"
    )
    return {r[0] for r in rows} & _COLUMNS


async def _rows() -> list[tuple]:
    return [
        tuple(r)
        for r in await _execute(
            "SELECT m.number, m.media_conversion_status, m.media_attachment_id IS NOT NULL, m.lock_version"
            " FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key ORDER BY m.number",
            key=_KEY,
        )
    ]


async def _convert_and_purge_second() -> None:
    """Meeting 2 gets an audio copy whose upload was purged: only ``media_audio_attachment_id`` is set."""
    await _attachment("mig-0111-audio.ogg", 2, "audio/ogg")
    await _execute(
        "UPDATE meetings SET media_audio_attachment_id = (SELECT id FROM attachments WHERE disk_filename = :name),"
        " media_conversion_status = 'ready', media_conversion = '{\"attempts\": 1}'::jsonb,"
        " media_converted_at = now(), media_original_purged_at = now()" + _WHERE,
        key=_KEY,
        number=2,
        name="mig-0111-audio.ogg",
    )


async def test_upgrade_adds_the_columns_and_the_downgrade_keeps_every_recording() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert await _columns() == set()
        await _seed()

        _alembic("upgrade", revision)
        assert await _columns() == _COLUMNS
        assert await _rows() == [(1, None, True, 1), (2, None, False, 1)]
        with pytest.raises(IntegrityError):
            await _execute("UPDATE meetings SET media_conversion_status = 'done'" + _WHERE, key=_KEY, number=1)
        await _convert_and_purge_second()

        _alembic("downgrade", down)
        assert await _columns() == set()
        # The purged meeting's audio copy became its recording; nothing was deleted.
        rows = await _execute(
            "SELECT m.number, a.disk_filename FROM meetings m JOIN projects p ON p.id = m.project_id"
            " JOIN attachments a ON a.id = m.media_attachment_id WHERE p.key = :key ORDER BY m.number",
            key=_KEY,
        )
        assert [tuple(r) for r in rows] == [(1, "mig-0111-call.mp3"), (2, "mig-0111-audio.ogg")]

        _alembic("upgrade", revision)
        assert await _rows() == [(1, None, True, 1), (2, None, True, 1)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
