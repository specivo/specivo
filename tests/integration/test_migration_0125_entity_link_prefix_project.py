"""Migration 0125 adds ``entity_links.prefix_project_id`` and queues a link graph rebuild.

Seeded at 0125: project ``MRPA`` links its own page twice, once as a plain
row and once as the own-wiki reading of a ``[[MRPB:Home]]`` link (carrying
``MRPB``). The downgrade deletes the second row (the old code never stores
it) and drops the column; the upgrade adds it back and clears
``links_rebuilt_at``, so the backfill stores the rows again.

Runs Alembic in a subprocess against the test database (``serial``); ends at
head even when an assertion fails, and deletes what it inserted.
"""

from __future__ import annotations

import pytest

from tests.integration.test_migration_0124_relink_cross_project_wiki_links import (
    _alembic,
    _execute,
    _project_with_page,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_KEYS = ("MRPA", "MRPB")


async def _cleanup() -> None:
    for key in _KEYS:
        await _execute("DELETE FROM projects WHERE key = :key", key=key)


async def _seed() -> None:
    for key in _KEYS:
        await _project_with_page(key)
    for slug, prefix in (("home", None), ("mrpbhome", "MRPB")):
        await _execute(
            "INSERT INTO entity_links (source_type, source_wiki_page_id, source_project_id, kind, target_type,"
            " target_wiki_page_id, target_project_id, target_ref, prefix_project_id, origin)"
            " SELECT 'wiki_page', wp.id, p.id, 'wiki_link', 'wiki_page', wp.id, p.id, :slug,"
            " (SELECT id FROM projects WHERE key = :prefix), 'text'"
            " FROM wiki_pages wp JOIN wikis w ON w.id = wp.wiki_id JOIN projects p ON p.id = w.project_id"
            " WHERE p.key = 'MRPA'",
            slug=slug,
            prefix=prefix or "",
        )


async def _refs() -> list[str]:
    rows = await _execute(
        "SELECT l.target_ref FROM entity_links l JOIN projects p ON p.id = l.source_project_id"
        " WHERE p.key = 'MRPA' ORDER BY l.target_ref"
    )
    return [row[0] for row in rows]


async def _has_column() -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'entity_links'"
        " AND column_name = 'prefix_project_id'"
    )
    return bool(rows)


async def test_downgrade_drops_the_second_readings_and_upgrade_queues_a_rebuild() -> None:
    await _cleanup()
    try:
        await _seed()
        assert await _refs() == ["home", "mrpbhome"]

        _alembic("downgrade", "0124")
        assert not await _has_column()
        assert await _refs() == ["home"]

        await _execute("UPDATE projects SET links_rebuilt_at = now() WHERE key IN ('MRPA', 'MRPB')")
        _alembic("upgrade", "0125")
        assert await _has_column()
        rows = await _execute("SELECT links_rebuilt_at IS NULL FROM projects WHERE key IN ('MRPA', 'MRPB')")
        assert [row[0] for row in rows] == [True, True]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
