"""Migration 0124 queues a link graph rebuild of the projects with unresolved wiki links.

Seeded at 0123, all three projects stamped as fully indexed:

- ``MRWA``: a page with an unresolved ``wiki_link`` (what ``[[OTHER:Page]]``
  used to be stored as);
- ``MRWB``: a page whose only ``wiki_link`` is resolved;
- ``MRWC``: a page with an unresolved ``mention`` and no wiki link.

The upgrade clears ``links_rebuilt_at`` of ``MRWA`` only, so the hourly
backfill rebuilds it; the downgrade changes nothing, and a second upgrade
finds nothing more to clear.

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
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0124_relink_cross_project_wiki_links.py"
_KEYS = ("MRWA", "MRWB", "MRWC")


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
    # Wikis, pages and links go with their project (ON DELETE CASCADE).
    for key in _KEYS:
        await _execute("DELETE FROM projects WHERE key = :key", key=key)


async def _project_with_page(key: str) -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence,"
        " links_rebuilt_at) VALUES (:name, :identifier, :key, :path, 1, false, false, 0, now())",
        name=key,
        identifier=key.lower(),
        key=key,
        path=key.lower(),
    )
    await _execute("INSERT INTO wikis (project_id) SELECT id FROM projects WHERE key = :key", key=key)
    await _execute(
        "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT w.id, 'Home', 'home'"
        " FROM wikis w JOIN projects p ON p.id = w.project_id WHERE p.key = :key",
        key=key,
    )


async def _link(key: str, kind: str, slug: str, *, resolved: bool) -> None:
    await _execute(
        "INSERT INTO entity_links (source_type, source_wiki_page_id, source_project_id, kind, target_type,"
        " target_wiki_page_id, target_project_id, target_ref, origin)"
        " SELECT 'wiki_page', wp.id, p.id, :kind, 'wiki_page', CASE WHEN CAST(:resolved AS boolean) THEN wp.id END,"
        " p.id, :slug,"
        " 'text' FROM wiki_pages wp JOIN wikis w ON w.id = wp.wiki_id JOIN projects p ON p.id = w.project_id"
        " WHERE p.key = :key",
        key=key,
        kind=kind,
        slug=slug,
        resolved=resolved,
    )


async def _seed() -> None:
    for key in _KEYS:
        await _project_with_page(key)
    await _link("MRWA", "wiki_link", "othersome-page", resolved=False)
    await _link("MRWB", "wiki_link", "home", resolved=True)
    await _link("MRWC", "mention", "missing", resolved=False)


async def _indexed() -> dict[str, bool]:
    rows = await _execute(
        "SELECT key, links_rebuilt_at IS NOT NULL FROM projects WHERE key IN (:a, :b, :c)",
        a=_KEYS[0],
        b=_KEYS[1],
        c=_KEYS[2],
    )
    return {row[0]: row[1] for row in rows}


async def test_upgrade_queues_a_rebuild_of_projects_with_unresolved_wiki_links() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        assert await _indexed() == {"MRWA": True, "MRWB": True, "MRWC": True}

        _alembic("upgrade", revision)
        assert await _indexed() == {"MRWA": False, "MRWB": True, "MRWC": True}

        _alembic("downgrade", down)
        assert await _indexed() == {"MRWA": False, "MRWB": True, "MRWC": True}

        await _execute("UPDATE projects SET links_rebuilt_at = now() WHERE key = 'MRWA'")
        await _execute("DELETE FROM entity_links WHERE target_ref = 'othersome-page'")
        _alembic("upgrade", revision)
        assert await _indexed() == {"MRWA": True, "MRWB": True, "MRWC": True}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
