"""Migration 0117 lets passage link ranges carry offsets (``ck_passage_links_span``).

Seeded at 0116 with a range without offsets and a span of one passage, as
real data holds them. After the upgrade both are unchanged (a range without
offsets is whole passages); a range with a start offset, an end offset or
both is accepted, and the constraint still refuses a range starting at
offset 0, an end offset of 0, half a span of one passage and a span ending
before it starts. The downgrade clears the offsets of ranges only and the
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


async def _insert(name: str, *, end: bool, span: tuple[int | None, int | None]) -> None:
    """A link named by its ``link_type`` slot: one per type, so the names stay unique on the page."""
    await _execute(
        "INSERT INTO passage_links (conversation_id, passage_id, passage_number, end_passage_id,"
        " end_passage_number, span_start, span_end, link_type, target_wiki_page_id)"
        " SELECT :conversation, :passage, 1, :end_id, :end_number, :span_start, :span_end, :link_type, wp.id"
        " FROM wiki_pages wp JOIN wikis w ON w.id = wp.wiki_id JOIN projects p ON p.id = w.project_id"
        " WHERE p.key = :key",
        conversation=_CONVERSATION,
        passage=uuid.uuid4(),
        end_id=uuid.uuid4() if end else None,
        end_number=3 if end else None,
        span_start=span[0],
        span_end=span[1],
        link_type=name,
        key=_KEY,
    )


async def _links() -> dict[str, tuple]:
    rows = await _execute(
        "SELECT link_type, end_passage_number, span_start, span_end FROM passage_links"
        " WHERE conversation_id = :conversation",
        conversation=_CONVERSATION,
    )
    return {row[0]: tuple(row[1:]) for row in rows}


async def test_upgrade_keeps_ranges_whole_and_downgrade_clears_their_offsets() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        await _insert("discussed", end=True, span=(None, None))  # a range as real data holds it
        await _insert("action_for", end=False, span=(3, 9))  # a span of one passage
        with pytest.raises(IntegrityError):  # before the upgrade, a range takes no offsets
            await _insert("created_from", end=True, span=(4, None))

        _alembic("upgrade", revision)
        assert await _links() == {"discussed": (3, None, None), "action_for": (None, 3, 9)}

        # A range with offsets, each on its own: the end offset may be smaller (it is in another passage).
        await _execute("DELETE FROM passage_links WHERE conversation_id = :c", c=_CONVERSATION)
        for span in ((4, 2), (4, None), (None, 2)):
            await _insert("created_from", end=True, span=span)
            await _execute(
                "DELETE FROM passage_links WHERE conversation_id = :c AND link_type = 'created_from'", c=_CONVERSATION
            )
        for end, span in ((True, (0, None)), (True, (None, 0)), (False, (3, None)), (False, (5, 2))):
            with pytest.raises(IntegrityError):
                await _insert("created_from", end=end, span=span)

        await _insert("discussed", end=True, span=(4, 2))
        await _insert("action_for", end=False, span=(3, 9))
        _alembic("downgrade", down)
        # The range quotes whole passages again; the span of one passage stays.
        assert await _links() == {"discussed": (3, None, None), "action_for": (None, 3, 9)}
        with pytest.raises(IntegrityError):
            await _insert("created_from", end=True, span=(None, 2))

        _alembic("upgrade", revision)
        assert await _links() == {"discussed": (3, None, None), "action_for": (None, 3, 9)}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
