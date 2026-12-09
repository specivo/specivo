"""Migration 0137 records who purged a redaction and when, and lets a purged span redaction keep no text.

Seeded at 0136 with a span redaction, as real data holds it. After the
upgrade it is unchanged and not purged; it can then be purged (span and text
NULL, ``purged_at`` and ``purged_by_id`` set), a purge must name both, and a
row that is not purged still needs its whole span. The downgrade drops both
columns and keeps the purged row, which then reads as a redaction without
text, as the older check allows; its text stays gone.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.conversations.ids import uuid7_at

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0137_passage_redaction_purge.py"
_PROJECT = 9_137_000
_WHEN = datetime.now(UTC)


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


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_schema = 'conv' AND table_name = 'passage_redactions'"
    )
    return {row[0] for row in rows}


async def _cleanup() -> None:
    # Revisions, redactions and originals go with the conversation (ON DELETE CASCADE inside conv).
    await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=_PROJECT)


async def _seed() -> tuple[uuid.UUID, uuid.UUID]:
    conversation = (
        await _execute(
            "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
            " VALUES (:p, 'meeting', 1, 'Vault sync', 'project', 1) RETURNING id",
            p=_PROJECT,
        )
    )[0][0]
    revision, redaction = uuid7_at(_WHEN), uuid7_at(_WHEN)
    await _execute(
        "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action)"
        " VALUES ('meeting', :id, :c, 2, 'redact')",
        id=revision,
        c=conversation,
    )
    await _execute(
        "INSERT INTO conv.passage_redactions"
        ' (kind, id, conversation_id, passage_number, revision_id, start, "end", text)'
        " VALUES ('meeting', :id, :c, 2, :r, 18, 22, 'Tern')",
        id=redaction,
        c=conversation,
        r=revision,
    )
    return redaction, revision


async def test_upgrade_and_downgrade_keep_redactions_and_purges() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        assert "purged_at" not in await _columns()
        redaction, revision = await _seed()

        _alembic("upgrade", head)
        assert {"purged_at", "purged_by_id"} <= await _columns()
        rows = await _execute(
            'SELECT start, "end", text, purged_at, purged_by_id FROM conv.passage_redactions WHERE id = :id',
            id=redaction,
        )
        assert rows == [(18, 22, "Tern", None, None)]

        # A purge names who and when; a row that is not purged keeps its whole span.
        with pytest.raises(IntegrityError):
            await _execute(
                'UPDATE conv.passage_redactions SET start = NULL, "end" = NULL, text = NULL, purged_at = now()'
                " WHERE id = :id",
                id=redaction,
            )
        with pytest.raises(IntegrityError):
            await _execute("UPDATE conv.passage_redactions SET text = NULL WHERE id = :id", id=redaction)
        with pytest.raises(IntegrityError):
            await _execute(
                "UPDATE conv.passage_redactions SET purged_at = now(), purged_by_id = 1 WHERE id = :id", id=redaction
            )
        await _execute(
            'UPDATE conv.passage_redactions SET start = NULL, "end" = NULL, text = NULL,'
            " purged_at = now(), purged_by_id = 1 WHERE id = :id",
            id=redaction,
        )

        _alembic("downgrade", previous)
        assert "purged_at" not in await _columns()
        rows = await _execute(
            'SELECT start, "end", text, revision_id FROM conv.passage_redactions WHERE id = :id', id=redaction
        )
        assert rows == [(None, None, None, revision)]
        # The older check still holds a span redaction to its whole span.
        with pytest.raises(IntegrityError):
            await _execute(
                "INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id, start)"
                " SELECT kind, :id, conversation_id, 3, revision_id, 4 FROM conv.passage_redactions WHERE id = :old",
                id=uuid7_at(_WHEN),
                old=redaction,
            )
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
