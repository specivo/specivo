"""Migration 0117 lets passage link ranges carry offsets (``ck_passage_links_span``).

Seeded at 0116 with a range without offsets and a span of one passage, as
real data holds them. After the upgrade both are unchanged (a range without
offsets is whole passages); a range with a start offset, an end offset or
both is accepted, and the constraint still refuses a range starting at
offset 0, an end offset of 0, a negative offset, half a span of one passage
and an empty or reversed span. The downgrade clears the offsets of ranges
only (each one-sided shape too), stamps ``span_dropped_at`` on them, and the
old constraint refuses a range with offsets again.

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0117_passage_link_range_offsets.py"
_KEY = "MPRO"
_CONVERSATION = 9_117_000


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
    # The wiki, its page and the page's links go with the project (ON DELETE CASCADE).
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration range offsets', 'mpro', :key, 'mpro', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute("INSERT INTO wikis (project_id) SELECT id FROM projects WHERE key = :key", key=_KEY)
    await _execute(
        "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT w.id, 'Rollout', 'rollout'"
        " FROM wikis w JOIN projects p ON p.id = w.project_id WHERE p.key = :key",
        key=_KEY,
    )


async def _insert(name: str, *, end: bool, span: tuple[int | None, int | None], number: int = 1) -> None:
    """A link of type *name* on a fresh passage, told apart by *number* (its ``passage_number``)."""
    await _execute(
        "INSERT INTO passage_links (conversation_id, passage_id, passage_number, end_passage_id,"
        " end_passage_number, span_start, span_end, link_type, target_wiki_page_id)"
        " SELECT :conversation, :passage, :number, :end_id, :end_number, :span_start, :span_end, :link_type, wp.id"
        " FROM wiki_pages wp JOIN wikis w ON w.id = wp.wiki_id JOIN projects p ON p.id = w.project_id"
        " WHERE p.key = :key",
        conversation=_CONVERSATION,
        passage=uuid.uuid4(),
        number=number,
        end_id=uuid.uuid4() if end else None,
        end_number=number + 2 if end else None,
        span_start=span[0],
        span_end=span[1],
        link_type=name,
        key=_KEY,
    )


def _refused() -> pytest.RaisesExc[IntegrityError]:
    return pytest.raises(IntegrityError, match="ck_passage_links_span")


async def _links() -> dict[int, tuple]:
    rows = await _execute(
        "SELECT passage_number, end_passage_number, span_start, span_end FROM passage_links"
        " WHERE conversation_id = :conversation",
        conversation=_CONVERSATION,
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def _clear() -> None:
    await _execute("DELETE FROM passage_links WHERE conversation_id = :c", c=_CONVERSATION)


async def test_upgrade_keeps_ranges_whole_and_downgrade_clears_their_offsets() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        await _insert("discussed", end=True, span=(None, None), number=1)  # a range as real data holds it
        await _insert("discussed", end=False, span=(3, 9), number=2)  # a span of one passage
        with _refused():  # before the upgrade, a range takes no offsets
            await _insert("discussed", end=True, span=(4, None), number=3)

        _alembic("upgrade", revision)
        assert await _links() == {1: (3, None, None), 2: (None, 3, 9)}

        # A range with offsets, each on its own: the end offset may be smaller (it is in another passage).
        await _clear()
        for number, span in enumerate(((4, 2), (4, None), (None, 2)), start=1):
            await _insert("discussed", end=True, span=span, number=number)
        await _clear()
        refused = (
            (True, (0, None)),  # a range's start at 0 is stored as none
            (True, (None, 0)),
            (True, (-3, None)),
            (False, (3, None)),  # half a span of one passage, either way
            (False, (None, 5)),
            (False, (5, 2)),
            (False, (5, 5)),
            (False, (-1, 5)),
        )
        for end, span in refused:
            with _refused():
                await _insert("discussed", end=end, span=span)

        for number, span in enumerate(((4, 2), (4, None), (None, 2)), start=1):
            await _insert("discussed", end=True, span=span, number=number)
        await _insert("discussed", end=False, span=(3, 9), number=4)
        _alembic("downgrade", down)
        # The ranges quote whole passages again, and say their offsets were given up; the span of one passage stays.
        assert await _links() == {1: (3, None, None), 2: (4, None, None), 3: (5, None, None), 4: (None, 3, 9)}
        dropped = await _execute(
            "SELECT passage_number FROM passage_links WHERE conversation_id = :c AND span_dropped_at IS NOT NULL"
            " ORDER BY passage_number",
            c=_CONVERSATION,
        )
        assert [row[0] for row in dropped] == [1, 2, 3]
        with _refused():
            await _insert("discussed", end=True, span=(None, 2), number=5)

        _alembic("upgrade", revision)
        assert await _links() == {1: (3, None, None), 2: (4, None, None), 3: (5, None, None), 4: (None, 3, 9)}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
