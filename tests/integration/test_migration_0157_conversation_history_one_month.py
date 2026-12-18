"""Migration 0157 moves a redaction's rows into one month: its passage's, else the newest hidden row's.

Seeded at 0156 as an older version wrote it. A revision of May hidden by a
redaction of June (the month of its passage) gets a new id in June (same
``seq``, same text), the original is keyed by it, and no month is blocked; a
group already in one month is left alone. A redaction of the history alone
(its passage gone), written in May, that hid rows of May and June moves
with its ``redact`` row and the May row into June. The downgrade changes
nothing.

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


async def _passage(conversation: int, number: int, at: datetime) -> None:
    await _execute(
        "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
        " text_origin, text, lock_version)"
        " VALUES ('meeting', :id, :c, :p, :n, :n, :at, 'transcription', '[redacted]', 1)",
        id=uuid7_at(at),
        c=conversation,
        p=_PROJECT,
        n=number,
        at=at,
    )


async def _hidden(conversation: int, number: int, ats: list[datetime], redaction_at: datetime) -> dict:
    """``edit_text`` rows of *ats*, hidden by a redaction (and its ``redact`` row) of *redaction_at*."""
    ids: dict = {"revisions": [uuid7_at(at) for at in ats], "redact": uuid7_at(redaction_at)}
    ids["redaction"] = uuid7_at(redaction_at)
    rows = [(rid, "edit_text", '{"numbers": [1]}') for rid in ids["revisions"]]
    rows.append((ids["redact"], "redact", f'{{"numbers": [1], "redaction_id": "{ids["redaction"]}"}}'))
    for rid, action, details in rows:
        await _execute(
            "INSERT INTO conv.passage_revisions (kind, id, conversation_id, passage_number, action, old_text, details)"
            " VALUES ('meeting', :id, :c, :n, :a, '[redacted]', CAST(:d AS jsonb))",
            id=rid,
            c=conversation,
            n=number,
            a=action,
            d=details,
        )
    await _execute(
        "INSERT INTO conv.passage_redactions (kind, id, conversation_id, passage_number, revision_id)"
        " VALUES ('meeting', :id, :c, :n, :r)",
        id=ids["redaction"],
        c=conversation,
        n=number,
        r=ids["redact"],
    )
    for rid in ids["revisions"]:
        await _execute(
            "INSERT INTO conv.passage_revision_originals"
            " (kind, revision_id, conversation_id, redaction_id, old_text, details)"
            " VALUES ('meeting', :r, :c, :red, 'Vault combination 4417', CAST(:d AS jsonb))",
            r=rid,
            c=conversation,
            red=ids["redaction"],
            d='{"numbers": [1]}',
        )
    ids["revision"] = ids["revisions"][0]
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
        await _passage(conversation, 1, _JUNE)
        await _passage(conversation, 2, _JUNE)
        crossed = await _hidden(conversation, 1, [_MAY], _JUNE)
        same = await _hidden(conversation, 2, [_JUNE], _JUNE)
        history_only = await _hidden(conversation, 3, [_MAY, _JUNE], _MAY)
        seq = (await _execute("SELECT seq FROM conv.passage_revisions WHERE id = :id", id=crossed["revision"]))[0][0]
        # June: May's original points into it; May: the history-only redaction's June original points into it.
        assert await _blocked() == [month_of(history_only["redaction"]), month_of(crossed["redaction"])]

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
        # The history-only redaction (passage 3 is gone) moved whole into June, its newest hidden row's month.
        moved_redaction = await _execute(
            "SELECT r.id, r.revision_id, x.details->>'redaction_id' FROM conv.passage_redactions r"
            " JOIN conv.passage_revisions x ON x.kind = r.kind AND x.id = r.revision_id"
            " WHERE r.conversation_id = :c AND r.passage_number = 3",
            c=conversation,
        )
        assert len(moved_redaction) == 1
        new_redaction, new_redact, named = moved_redaction[0]
        assert new_redaction != history_only["redaction"] and month_of(new_redaction) == month_of(uuid7_at(_JUNE))
        assert month_of(new_redact) == month_of(uuid7_at(_JUNE)) and named == str(new_redaction)
        originals = await _execute(
            "SELECT revision_id, old_text FROM conv.passage_revision_originals WHERE redaction_id = :r",
            r=new_redaction,
        )
        assert len(originals) == 2
        assert {month_of(rid) for rid, _t in originals} == {month_of(uuid7_at(_JUNE))}
        assert {t for _rid, t in originals} == {"Vault combination 4417"}
        assert history_only["revisions"][1] in {rid for rid, _t in originals}  # already in June: kept its id

        _alembic("downgrade", previous)
        assert await _execute("SELECT 1 FROM conv.passage_revisions WHERE id = :id", id=moved) == [(1,)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
