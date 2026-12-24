"""Migration 0180: quote copies of decisions, and of issues made from action items.

Seeded at 0179: a meeting with a transcript of four passages and another
without one; decisions with an excerpt source (a range: its middle passage is
named too), with the meeting alone as source, and with no source; action
items with an issue (with an excerpt, without one, and one in the meeting
without a transcript) and one without an issue. After the upgrade the
decision with an excerpt and the three action-item issues have an
``unknown`` row each, with the numbers and parts the
excerpt covers (none without one), dated by the decision or the issue; the
others get none. A decision row goes with its decision. The downgrade drops
the decision rows and ``decision_id`` and keeps the issue rows.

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

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0180_quote_copies_items_and_decisions.py"
_KEY = "MQCI"
_NAME = "mig0180"
_LOGIN = "mig0180_author"
TEXTS = (
    "Good morning, everyone.",
    "The supplier moved the delivery to March.",
    "Then the launch moves too.",
    "Agreed, thanks all.",
)
PASSAGES = [uuid.uuid4() for _ in TEXTS]
_DECIDED = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
_FILED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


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


async def _one(sql: str, **params: object) -> int:
    [(value,)] = await _execute(sql, **params)
    return int(value)


async def _cleanup() -> None:
    project = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
    if project:
        conversations = await _execute("SELECT id FROM conv.conversations WHERE project_id = :p", p=project[0][0])
        for (conversation_id,) in conversations:
            await _execute("DELETE FROM passage_quote_copies WHERE conversation_id = :c", c=conversation_id)
        await _execute("DELETE FROM decisions WHERE project_id = :p", p=project[0][0])
        await _execute("DELETE FROM meetings WHERE project_id = :p", p=project[0][0])
        await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=project[0][0])
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _issue(number: int) -> int:
    return await _one(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, "
        "author_id, subject, lock_version, created_at) "
        "SELECT p.id, p.key, :n, t.id, s.id, pr.id, u.id, 'Book the supplier call', 0, :at "
        "FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u "
        "WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name AND u.login = :login "
        "RETURNING id",
        n=number,
        key=_KEY,
        name=_NAME,
        login=_LOGIN,
        at=_FILED,
    )


async def _conversation(project_id: int, number: int) -> int:
    return await _one(
        "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
        " VALUES (:p, 'meeting', :n, 'Supplier call', 'project', 1) RETURNING id",
        p=project_id,
        n=number,
    )


async def _meeting(project_id: int, number: int, conversation_id: int, status: str) -> int:
    return await _one(
        "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id, transcript_status)"
        " VALUES (:p, :n, 'Supplier call', now(), 1, :c, :s) RETURNING id",
        p=project_id,
        n=number,
        c=conversation_id,
        s=status,
    )


async def _seed() -> dict[str, int]:
    project_id = await _one(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration item copies', 'mqci', :key, 'mqci', 1, false, false, 0) RETURNING id",
        key=_KEY,
    )
    user_id = await _one(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0180@example.com', 'M') RETURNING id",
        login=_LOGIN,
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    conversation = await _conversation(project_id, 1)
    bare_conversation = await _conversation(project_id, 2)
    meeting = await _meeting(project_id, 1, conversation, "imported")
    bare = await _meeting(project_id, 2, bare_conversation, "none")
    for index, (passage_id, words) in enumerate(zip(PASSAGES, TEXTS, strict=True), start=1):
        await _execute(
            "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
            " start_ms, text_origin, text, lock_version)"
            " VALUES ('meeting', :id, :c, :p, :n, :n, now(), :ms, 'transcription', :t, 1)",
            id=passage_id,
            c=conversation,
            p=project_id,
            n=index,
            ms=(index - 1) * 4000,
            t=words,
        )
    return {
        "project": project_id,
        "user": user_id,
        "conversation": conversation,
        "bare_conversation": bare_conversation,
        "meeting": meeting,
        "bare": bare,
    }


async def _excerpt(conversation: int, first: int, last: int | None = None) -> int:
    excerpt_id = await _one(
        "INSERT INTO conv.excerpts (conversation_id, origin) VALUES (:c, 'person') RETURNING id", c=conversation
    )
    await _execute(
        "INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number,"
        " end_passage_id, end_passage_number) VALUES (:e, :c, 1, :pid, :n, :eid, :en)",
        e=excerpt_id,
        c=conversation,
        pid=PASSAGES[first - 1],
        n=first,
        eid=PASSAGES[last - 1] if last else None,
        en=last,
    )
    return excerpt_id


async def _decision(ids: dict[str, int], number: int, meeting: int | None, excerpt: int | None) -> int:
    return await _one(
        "INSERT INTO decisions (project_id, number, title, statement, author_id, origin, lock_version,"
        " source_meeting_id, source_excerpt_id, created_at)"
        " VALUES (:p, :n, 'Move the launch', 'The launch moves.', :u, 'person', 1, :m, :e, :at) RETURNING id",
        p=ids["project"],
        n=number,
        u=ids["user"],
        m=meeting,
        e=excerpt,
        at=_DECIDED,
    )


async def _item(meeting: int, project: int, issue: int | None, excerpt: int | None) -> None:
    await _execute(
        "INSERT INTO meeting_action_items (meeting_id, project_id, text, issue_id, excerpt_id, status, origin)"
        " VALUES (:m, :p, 'Book the supplier call', :i, :e, 'open', 'person')",
        m=meeting,
        p=project,
        i=issue,
        e=excerpt,
    )


async def _copies(*, decisions: bool = True) -> dict[tuple[str, int], tuple]:
    decision = "decision_id" if decisions else "NULL"
    rows = await _execute(
        f"SELECT issue_id, {decision}, conversation_id, link_id, quote_copy, copied_numbers, copied_parts,"
        " created_at IN (:d, :f)"
        " FROM passage_quote_copies WHERE conversation_id IN"
        " (SELECT id FROM conv.conversations WHERE project_id = (SELECT id FROM projects WHERE key = :key))"
        " ORDER BY id",
        key=_KEY,
        d=_DECIDED,
        f=_FILED,
    )
    return {(("issue", r[0]) if r[0] is not None else ("decision", r[1])): tuple(r[2:]) for r in rows}


async def _column() -> bool:
    rows = await _execute(
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_name = 'passage_quote_copies' AND column_name = 'decision_id'"
    )
    return bool(rows[0][0])


async def test_decisions_and_action_item_issues_become_unknown_copies_and_downgrade_keeps_the_issues() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        ids = await _seed()
        conv = ids["conversation"]
        ranged = await _decision(ids, 1, ids["meeting"], await _excerpt(conv, 2, 4))
        await _decision(ids, 2, ids["meeting"], None)  # the meeting alone: no words of a passage
        await _decision(ids, 3, None, None)
        with_excerpt, typed, bare = await _issue(1), await _issue(2), await _issue(3)
        await _item(ids["meeting"], ids["project"], with_excerpt, await _excerpt(conv, 3))
        await _item(ids["meeting"], ids["project"], typed, None)
        await _item(ids["bare"], ids["project"], bare, None)  # no transcript yet: one may be imported later
        await _item(ids["meeting"], ids["project"], None, await _excerpt(conv, 1))  # no issue

        _alembic("upgrade", head)
        whole = [{"from": 2, "to": 4, "span_start": None, "span_end": None}]
        one = [{"from": 3, "to": None, "span_start": None, "span_end": None}]
        assert await _copies() == {
            ("decision", ranged): (conv, None, "unknown", [2, 3, 4], whole, True),
            ("issue", with_excerpt): (conv, None, "unknown", [3], one, True),
            ("issue", typed): (conv, None, "unknown", [], None, True),
            ("issue", bare): (ids["bare_conversation"], None, "unknown", [], None, True),
        }
        # Exactly one target per row.
        with pytest.raises(IntegrityError, match="ck_passage_quote_copies_one_target"):
            await _execute(
                "INSERT INTO passage_quote_copies (conversation_id, issue_id, decision_id, quote_copy, copied_numbers)"
                " VALUES (:c, :i, :d, 'unknown', '{}')",
                c=conv,
                i=typed,
                d=ranged,
            )
        # A decision row goes with its decision.
        await _execute("DELETE FROM decisions WHERE id = :id", id=ranged)
        assert ("decision", ranged) not in await _copies()
        ranged = await _decision(ids, 4, ids["meeting"], await _excerpt(conv, 1))
        await _execute(
            "INSERT INTO passage_quote_copies (conversation_id, decision_id, quote_copy, copied_numbers)"
            " VALUES (:c, :d, 'unknown', '{1}')",
            c=conv,
            d=ranged,
        )

        _alembic("downgrade", previous)
        assert not await _column()
        kept = {("issue", with_excerpt), ("issue", typed), ("issue", bare)}
        assert set(await _copies(decisions=False)) == kept
        # Upgrading again adds the kept issue rows no second time.
        _alembic("upgrade", head)
        rows = await _execute(
            "SELECT count(*) FROM passage_quote_copies WHERE issue_id IN (:a, :b, :c)", a=with_excerpt, b=typed, c=bare
        )
        assert rows[0][0] == 3
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
