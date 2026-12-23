"""Migration 0179 adds ``passage_quote_copies``: each ``created_from`` link to an issue becomes an unknown copy.

Seeded at 0178: a meeting with five passages, two issues and links of every
shape the backfill reads: a ``created_from`` link to a range (its middle
passage must be named too), one of two parts (a span and a whole passage),
one whose excerpt is gone, a ``created_from`` link to a page and a
``discussed`` link. After the upgrade each ``created_from`` link to an issue
has an ``unknown`` copy row with the numbers and parts its excerpt covers
(for information: an unknown copy matches any passage), dated by the link;
the others get none. The record outlives its link (``link_id`` is cleared),
and goes with its issue. The downgrade drops the table.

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
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0179_passage_link_quote_copies.py"
_KEY = "MQCP"
_NAME = "mig0179"
_LOGIN = "mig0179_author"
_GONE_EXCERPT = 9_179_999_999
TEXTS = (
    "Good morning, everyone.",
    "The supplier moved the delivery to March.",
    "Then the launch moves too.",
    "We keep the beta on schedule.",
    "Agreed, thanks all.",
)
PASSAGES = [uuid.uuid4() for _ in TEXTS]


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
    project = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
    if project:
        conversations = await _execute("SELECT id FROM conv.conversations WHERE project_id = :p", p=project[0][0])
        for (conversation_id,) in conversations:
            await _execute("DELETE FROM passage_links WHERE conversation_id = :c", c=conversation_id)
        await _execute("DELETE FROM conv.conversations WHERE project_id = :p", p=project[0][0])
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _issue(number: int) -> int:
    rows = await _execute(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, "
        "author_id, subject, lock_version) "
        "SELECT p.id, p.key, :n, t.id, s.id, pr.id, u.id, 'Delivery follow-up', 0 "
        "FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u "
        "WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name AND u.login = :login "
        "RETURNING id",
        n=number,
        key=_KEY,
        name=_NAME,
        login=_LOGIN,
    )
    return int(rows[0][0])


async def _seed() -> dict[str, int]:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration copies', 'mqcp', :key, 'mqcp', 1, false, false, 0)",
        key=_KEY,
    )
    [(project_id,)] = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'mig0179@example.com', 'M')", login=_LOGIN
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    await _execute("INSERT INTO wikis (project_id) VALUES (:p)", p=project_id)
    [(page_id,)] = await _execute(
        "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT id, 'Launch', 'launch' FROM wikis"
        " WHERE project_id = :p RETURNING id",
        p=project_id,
    )
    [(conversation_id,)] = await _execute(
        "INSERT INTO conv.conversations (project_id, kind, number, title, access, lock_version)"
        " VALUES (:p, 'meeting', 1, 'Launch call', 'project', 1) RETURNING id",
        p=project_id,
    )
    for index, (passage_id, words) in enumerate(zip(PASSAGES, TEXTS, strict=True), start=1):
        await _execute(
            "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
            " start_ms, text_origin, text, lock_version)"
            " VALUES ('meeting', :id, :c, :p, :n, :n, now(), :ms, 'transcription', :t, 1)",
            id=passage_id,
            c=conversation_id,
            p=project_id,
            n=index,
            ms=(index - 1) * 4000,
            t=words,
        )
    return {"page": page_id, "conversation": conversation_id, "issue": await _issue(1), "other": await _issue(2)}


async def _excerpt(conversation: int, *parts: tuple[int, int | None, int | None, int | None]) -> int:
    [(excerpt_id,)] = await _execute(
        "INSERT INTO conv.excerpts (conversation_id, origin) VALUES (:c, 'person') RETURNING id", c=conversation
    )
    for position, (first, last, start, end) in enumerate(parts, start=1):
        await _execute(
            "INSERT INTO conv.excerpt_parts (excerpt_id, conversation_id, position, passage_id, passage_number,"
            " end_passage_id, end_passage_number, span_start, span_end)"
            " VALUES (:e, :c, :pos, :pid, :n, :eid, :en, :s, :t)",
            e=excerpt_id,
            c=conversation,
            pos=position,
            pid=PASSAGES[first - 1],
            n=first,
            eid=PASSAGES[last - 1] if last else None,
            en=last,
            s=start,
            t=end,
        )
    return int(excerpt_id)


async def _link(ids: dict[str, int], excerpt_id: int, link_type: str, target: str = "issue") -> int:
    issue = ids[target] if target in ("issue", "other") else None
    [(link_id,)] = await _execute(
        "INSERT INTO passage_links (conversation_id, excerpt_id, link_type, target_issue_id, target_wiki_page_id,"
        " origin, created_at) VALUES (:c, :e, :t, :i, :p, 'person', '2026-11-30 09:00:00+00') RETURNING id",
        c=ids["conversation"],
        e=excerpt_id,
        t=link_type,
        i=issue,
        p=None if issue else ids["page"],
    )
    return int(link_id)


async def _copies(conversation: int) -> dict[int | None, tuple]:
    rows = await _execute(
        "SELECT link_id, issue_id, quote_copy, copied_numbers, copied_parts,"
        " created_at = '2026-11-30 09:00:00+00'::timestamptz"
        " FROM passage_quote_copies WHERE conversation_id = :c ORDER BY id",
        c=conversation,
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def _table() -> bool:
    rows = await _execute("SELECT to_regclass('public.passage_quote_copies') IS NOT NULL")
    return bool(rows[0][0])


async def test_existing_created_from_links_become_unknown_copies_and_downgrade_drops_them() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        ids = await _seed()
        conv = ids["conversation"]
        ranged = await _link(ids, await _excerpt(conv, (2, 4, None, None)), "created_from")
        parted = await _link(ids, await _excerpt(conv, (1, None, 0, 4), (5, None, None, None)), "created_from", "other")
        gone = await _link(ids, _GONE_EXCERPT, "created_from")
        await _link(ids, await _excerpt(conv, (3, None, None, None)), "created_from", "page")
        await _link(ids, await _excerpt(conv, (3, None, None, None)), "discussed")

        _alembic("upgrade", head)
        assert await _copies(conv) == {
            ranged: (
                ids["issue"],
                "unknown",
                [2, 3, 4],
                [{"from": 2, "to": 4, "span_start": None, "span_end": None}],
                True,
            ),
            parted: (
                ids["other"],
                "unknown",
                [1, 5],
                [
                    {"from": 1, "to": None, "span_start": 0, "span_end": 4},
                    {"from": 5, "to": None, "span_start": None, "span_end": None},
                ],
                True,
            ),
            gone: (ids["issue"], "unknown", [], None, True),
        }
        # The record outlives its link, and goes with its issue.
        await _execute("DELETE FROM passage_links WHERE id = :id", id=ranged)
        await _execute("DELETE FROM issues WHERE id = :id", id=ids["other"])
        after = await _copies(conv)
        assert set(after) == {None, gone} and after[None][0] == ids["issue"]

        _alembic("downgrade", previous)
        assert not await _table()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
