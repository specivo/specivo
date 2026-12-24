"""Migration 0178 allows the ``unredact`` action in the transcript history, and its downgrade removes those rows.

Seeded at 0177 with an ``edit_text`` and a ``redact`` row, as real data holds
them. After the upgrade both are unchanged and an ``unredact`` row can be
written; the downgrade deletes the ``unredact`` row only, and the older check
refuses the action again.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.conversations.ids import uuid7_at

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0178_passage_unredact_action.py"
_PROJECT = 9_178_000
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


async def _cleanup() -> None:
    # Revisions go with the conversation (ON DELETE CASCADE inside conv).
    await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=_PROJECT)


async def _row(conversation: int, action: str, new_text: str | None = None) -> None:
    await _execute(
        "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action, new_text)"
        " VALUES ('meeting', :id, :c, 2, :a, :t)",
        id=uuid7_at(_WHEN),
        c=conversation,
        a=action,
        t=new_text,
    )


async def _actions(conversation: int) -> list[str]:
    rows = await _execute(
        "SELECT action FROM conv.passage_revisions WHERE conversation_id = :c ORDER BY seq", c=conversation
    )
    return [row[0] for row in rows]


async def test_upgrade_allows_unredact_rows_and_downgrade_removes_them() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        conversation = (
            await _execute(
                "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
                " VALUES (:p, 'meeting', 1, 'Vault sync', 'project', 1) RETURNING id",
                p=_PROJECT,
            )
        )[0][0]
        await _row(conversation, "edit_text", "We ship on Friday.")
        await _row(conversation, "redact")
        with pytest.raises(IntegrityError):
            await _row(conversation, "unredact")

        _alembic("upgrade", head)
        await _row(conversation, "unredact", "Saffron Hall")
        assert await _actions(conversation) == ["edit_text", "redact", "unredact"]

        _alembic("downgrade", previous)
        assert await _actions(conversation) == ["edit_text", "redact"]
        with pytest.raises(IntegrityError):
            await _row(conversation, "unredact")
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
