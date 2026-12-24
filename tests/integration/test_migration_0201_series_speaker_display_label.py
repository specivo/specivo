"""Migration 0201 adds the label as first heard to the series speaker memory.

Upgrade: ``meeting_series_speakers.display_label`` is added and filled with
the normalised label of every existing row (the original case is not kept
anywhere the migration may read), then made NOT NULL. Downgrade drops the
column and keeps the rows.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real (Alembic runs on its own connection), so they
are deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0201_series_speaker_display_label.py"
_KEY = "MDL"
_LOGIN = "migration-0201-author"
_SERIES = "(SELECT s.id FROM meeting_series s JOIN projects p ON p.id = s.project_id WHERE p.key = :key)"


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
    """A project, a user and a series that remembers two labels, written at the revision before 0201."""
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration speaker labels', 'mdl', :key, 'mdl', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0201@example.com', 'Migration author')",
        login=_LOGIN,
    )
    await _execute(
        "INSERT INTO meeting_series (project_id, name, title, duration_minutes, dtstart, timezone, recurrence,"
        " lock_version, author_id)"
        " SELECT p.id, 'Weekly sync', 'Weekly sync', 30, '2026-12-07T03:00:00Z', 'Asia/Bangkok',"
        ' \'{"freq": "weekly", "byday": ["MO"]}\'::jsonb, 1, u.id'
        " FROM projects p, users u WHERE p.key = :key AND u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )
    for label in ("alex kim", "team lead"):
        await _execute(
            f"INSERT INTO meeting_series_speakers (series_id, label_normalized, user_id) SELECT {_SERIES}, :label, u.id"
            " FROM users u WHERE u.login = :login",
            key=_KEY,
            login=_LOGIN,
            label=label,
        )


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'meeting_series_speakers'"
    )
    return {r[0] for r in rows}


async def test_upgrade_fills_the_normalised_label_and_downgrade_drops_the_column() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert "display_label" not in await _columns()
        await _seed()

        _alembic("upgrade", revision)
        rows = await _execute(
            f"SELECT label_normalized, display_label FROM meeting_series_speakers WHERE series_id = {_SERIES}"
            " ORDER BY label_normalized",
            key=_KEY,
        )
        assert [tuple(r) for r in rows] == [("alex kim", "alex kim"), ("team lead", "team lead")]
        nullable = await _execute(
            "SELECT is_nullable FROM information_schema.columns"
            " WHERE table_name = 'meeting_series_speakers' AND column_name = 'display_label'"
        )
        assert nullable == [("NO",)]

        _alembic("downgrade", down)
        assert "display_label" not in await _columns()
        count = await _execute(f"SELECT count(*) FROM meeting_series_speakers WHERE series_id = {_SERIES}", key=_KEY)
        assert count == [(2,)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
