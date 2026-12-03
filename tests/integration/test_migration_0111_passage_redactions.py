"""Migration 0111 adds transcript redaction: the ``redact`` action and the two tables of hidden text.

Seeded at 0110 with a meeting, a passage and an edit in its history. After the
upgrade nothing has changed and a redaction can be stored; the span check
refuses a half-given span. The downgrade drops both tables (the hidden text
goes with them), deletes the ``redact`` rows and keeps the placeholder in the
passage and the history; upgrading again gives an empty, working state.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0111_passage_redactions.py"
_KEY = "MGR"
_TABLES = {"passage_redactions", "passage_revision_originals"}
_MEETING = "(SELECT m.id FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key)"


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


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration redactions', 'mgr', :key, 'mgr', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, status, transcript_status, lock_version,"
        " passage_sequence) SELECT id, 1, 'Vault sync', now(), 'held', 'imported', 1, 1 FROM projects"
        " WHERE key = :key",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO passages (meeting_id, project_id, number, position, text, lock_version)"
        f" SELECT m.id, m.project_id, 1, 1, 'Code 4417.', 1 FROM meetings m WHERE m.id = {_MEETING}",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO passage_revisions (meeting_id, passage_number, action, old_text, new_text, details)"
        f" VALUES ({_MEETING}, 1, 'edit_text', 'Code 4471.', 'Code 4417.', '{{\"numbers\": [1]}}'::jsonb)",
        key=_KEY,
    )


async def _redact() -> None:
    """What a redaction stores, written by hand: the placeholder in place, the text in the new tables."""
    rows = await _execute(
        "INSERT INTO passage_revisions (meeting_id, passage_number, action, details)"
        f" VALUES ({_MEETING}, 1, 'redact', '{{\"numbers\": [1]}}'::jsonb) RETURNING id",
        key=_KEY,
    )
    redact_id = rows[0][0]
    rows = await _execute(
        'INSERT INTO passage_redactions (meeting_id, passage_number, revision_id, start, "end", text)'
        f" VALUES ({_MEETING}, 1, :rid, 5, 9, '4417') RETURNING id",
        key=_KEY,
        rid=redact_id,
    )
    await _execute(
        "INSERT INTO passage_revision_originals (revision_id, redaction_id, old_text, new_text)"
        f" SELECT r.id, :red, r.old_text, r.new_text FROM passage_revisions r"
        f" WHERE r.meeting_id = {_MEETING} AND r.action = 'edit_text'",
        key=_KEY,
        red=rows[0][0],
    )
    await _execute(
        "UPDATE passage_revisions SET old_text = '[redacted]', new_text = '[redacted]'"
        f" WHERE meeting_id = {_MEETING} AND action = 'edit_text'",
        key=_KEY,
    )
    await _execute(f"UPDATE passages SET text = 'Code [redacted].' WHERE meeting_id = {_MEETING}", key=_KEY)


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT table_name FROM information_schema.tables"
        " WHERE table_name IN ('passage_redactions', 'passage_revision_originals')"
    )
    return {r[0] for r in rows}


async def _history() -> list[tuple]:
    rows = await _execute(
        f"SELECT action, old_text, new_text FROM passage_revisions WHERE meeting_id = {_MEETING} ORDER BY id",
        key=_KEY,
    )
    return [tuple(r) for r in rows]


async def test_upgrade_stores_redactions_and_the_downgrade_keeps_only_the_placeholder() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert await _tables() == set()
        await _seed()
        with pytest.raises(IntegrityError):
            await _execute(
                f"INSERT INTO passage_revisions (meeting_id, action) VALUES ({_MEETING}, 'redact')", key=_KEY
            )

        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        assert await _history() == [("edit_text", "Code 4471.", "Code 4417.")]
        await _redact()
        with pytest.raises(IntegrityError):
            await _execute(
                'INSERT INTO passage_redactions (meeting_id, passage_number, revision_id, start, "end", text)'
                f" SELECT {_MEETING}, 1, r.id, 5, NULL, 'x' FROM passage_revisions r"
                f" WHERE r.meeting_id = {_MEETING} AND r.action = 'redact'",
                key=_KEY,
            )

        _alembic("downgrade", down)
        assert await _tables() == set()
        assert await _history() == [("edit_text", "[redacted]", "[redacted]")]
        passage = await _execute(f"SELECT text FROM passages WHERE meeting_id = {_MEETING}", key=_KEY)
        assert passage[0][0] == "Code [redacted]."

        _alembic("upgrade", revision)
        assert await _tables() == _TABLES
        await _redact()
        count = await _execute("SELECT count(*) FROM passage_redactions WHERE meeting_id = " + _MEETING, key=_KEY)
        assert count[0][0] == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
