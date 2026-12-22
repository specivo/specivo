"""Migration 0179 records quote copies on passage links: existing ``created_from`` links become ``unknown`` copies.

Seeded at 0178: a meeting with five passages and links of every shape the
backfill reads: a ``created_from`` link to a range (its middle passage must be
named too), one of two parts (a span and a whole passage), one whose excerpt
is gone, and a ``discussed`` link. After the upgrade every ``created_from``
link is ``unknown`` with the numbers and parts its excerpt covers, dated by
the link; the ``discussed`` link records nothing. The downgrade drops the
columns again.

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


async def _seed() -> dict[str, int]:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration copies', 'mqcp', :key, 'mqcp', 1, false, false, 0)",
        key=_KEY,
    )
    [(project_id,)] = await _execute("SELECT id FROM projects WHERE key = :key", key=_KEY)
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
    return {"page": page_id, "conversation": conversation_id}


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


async def _link(ids: dict[str, int], excerpt_id: int, link_type: str) -> int:
    [(link_id,)] = await _execute(
        "INSERT INTO passage_links (conversation_id, excerpt_id, link_type, target_wiki_page_id, origin, created_at)"
        " VALUES (:c, :e, :t, :p, 'person', '2026-11-30 09:00:00+00') RETURNING id",
        c=ids["conversation"],
        e=excerpt_id,
        t=link_type,
        p=ids["page"],
    )
    return int(link_id)


async def _copies() -> dict[int, tuple]:
    rows = await _execute(
        "SELECT l.id, l.quote_copy, l.copied_numbers, l.copied_parts, l.quote_copied_at = l.created_at"
        " FROM passage_links l JOIN conv.conversations c ON c.id = l.conversation_id"
        " JOIN projects p ON p.id = c.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {int(row[0]): tuple(row[1:]) for row in rows}


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'passage_links'"
        " AND column_name IN ('quote_copy', 'quote_copied_at', 'copied_numbers', 'copied_parts')"
    )
    return {row[0] for row in rows}


async def test_existing_created_from_links_become_unknown_copies_and_downgrade_drops_them() -> None:
    head, previous = _revisions()
    await _cleanup()
    _alembic("downgrade", previous)
    try:
        ids = await _seed()
        conv = ids["conversation"]
        ranged = await _link(ids, await _excerpt(conv, (2, 4, None, None)), "created_from")
        parted = await _link(ids, await _excerpt(conv, (1, None, 0, 4), (5, None, None, None)), "created_from")
        gone = await _link(ids, _GONE_EXCERPT, "created_from")
        discussed = await _link(ids, await _excerpt(conv, (3, None, None, None)), "discussed")

        _alembic("upgrade", head)
        copies = await _copies()
        assert copies[ranged] == (
            "unknown",
            [2, 3, 4],
            [{"from": 2, "to": 4, "span_start": None, "span_end": None}],
            True,
        )
        assert copies[parted] == (
            "unknown",
            [1, 5],
            [
                {"from": 1, "to": None, "span_start": 0, "span_end": 4},
                {"from": 5, "to": None, "span_start": None, "span_end": None},
            ],
            True,
        )
        assert copies[gone] == ("unknown", [], None, True)
        assert copies[discussed] == (None, None, None, None)

        _alembic("downgrade", previous)
        assert await _columns() == set()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
