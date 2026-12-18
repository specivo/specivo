"""Migration 0157 moves a hidden revision into the month of the redaction that hid it.

Seeded at 0156 as an older version wrote it: a revision of one month, hidden
by a redaction of the next, its original pointing across the month boundary.
After the upgrade the revision has a new id in the redaction's month (same
``seq``, same text), the original is keyed by it, and no month is blocked;
a pair already in one month is left alone. The downgrade changes nothing.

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
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.conversations import api as conversations
from specivo.conversations.ids import month_of, uuid7_at

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0157_conversation_history_one_month.py"
_PROJECT = 9_157_000
_MAY = datetime(2026, 5, 31, 23, 50, tzinfo=UTC)
_JUNE = datetime(2026, 6, 1, 0, 10, tzinfo=UTC)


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
    # Revisions, redactions and originals go with the conversation (ON DELETE CASCADE inside conv).
    await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=_PROJECT)


async def _hidden(conversation: int, number: int, at: datetime, redaction_at: datetime) -> dict[str, uuid.UUID]:
    """An ``edit_text`` row of *at*, hidden by a redaction (and its ``redact`` row) of *redaction_at*."""
    ids = {"revision": uuid7_at(at), "redact": uuid7_at(redaction_at), "redaction": uuid7_at(redaction_at)}
    for key, action in (("revision", "edit_text"), ("redact", "redact")):
        await _execute(
            "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action, old_text, details)"
            " VALUES ('meeting', :id, :c, :n, :a, '[redacted]', CAST(:d AS jsonb))",
            id=ids[key],
            c=conversation,
            n=number,
            a=action,
            d='{"numbers": [1]}',
        )
    await _execute(
        "INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id)"
        " VALUES ('meeting', :id, :c, :n, :r)",
        id=ids["redaction"],
        c=conversation,
        n=number,
        r=ids["redact"],
    )
    await _execute(
        "INSERT INTO conv.passage_revision_originals"
        " (kind, revision_id, conversation_id, redaction_id, old_text, details)"
        " VALUES ('meeting', :r, :c, :red, 'Vault combination 4417', CAST(:d AS jsonb))",
        r=ids["revision"],
        c=conversation,
        red=ids["redaction"],
        d='{"numbers": [1]}',
    )
    return ids


async def _blocked() -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with AsyncSession(engine) as session:
            return (await conversations.blocked_partition_months(session, used=["meeting"])).get("meeting", [])
    finally:
        await engine.dispose()


async def test_a_hidden_revision_of_another_month_moves_into_its_redactions_month() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        conversation = (
            await _execute(
                "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
                " VALUES (:p, 'meeting', 1, 'Month end call', 'project', 1) RETURNING id",
                p=_PROJECT,
            )
        )[0][0]
        crossed = await _hidden(conversation, 1, _MAY, _JUNE)
        same = await _hidden(conversation, 2, _JUNE, _JUNE)
        seq = (await _execute("SELECT seq FROM conv.passage_revisions WHERE id = :id", id=crossed["revision"]))[0][0]
        assert await _blocked() == [month_of(crossed["redaction"])]  # June: May's original points into it

        _alembic("upgrade", head)

        rows = await _execute(
            "SELECT o.revision_id, o.old_text, o.details, r.seq, r.passage_number"
            " FROM conv.passage_revision_originals o JOIN conv.passage_revisions r"
            " ON r.kind = o.kind AND r.id = o.revision_id WHERE o.redaction_id = :red",
            red=crossed["redaction"],
        )
        assert len(rows) == 1
        moved, old_text, details, moved_seq, number = rows[0]
        assert moved != crossed["revision"]
        assert month_of(moved) == month_of(crossed["redaction"])
        assert (old_text, details, moved_seq, number) == ("Vault combination 4417", {"numbers": [1]}, seq, 1)
        assert await _execute("SELECT 1 FROM conv.passage_revisions WHERE id = :id", id=crossed["revision"]) == []
        # The pair already in one month kept its ids.
        assert await _execute(
            "SELECT 1 FROM conv.passage_revision_originals WHERE revision_id = :id", id=same["revision"]
        ) == [(1,)]
        assert await _blocked() == []

        _alembic("downgrade", previous)
        assert await _execute("SELECT 1 FROM conv.passage_revisions WHERE id = :id", id=moved) == [(1,)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
