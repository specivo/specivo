"""Existing text links retain both their source date and their original write date across migration."""

from datetime import UTC, datetime

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.integration.test_migration_0124_relink_cross_project_wiki_links import (
    _alembic,
    _execute,
    _link,
    _project_with_page,
)

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_KEY = "SDMIG"
_SOURCE = datetime(2025, 6, 1, tzinfo=UTC)
_WRITTEN = datetime(2025, 8, 1, tzinfo=UTC)


async def _dates() -> list:
    return await _execute(
        "SELECT l.created_at FROM entity_links l JOIN projects p ON p.id = l.source_project_id WHERE p.key = :key",
        key=_KEY,
    )


async def test_source_dates_round_trip():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    migration = next(item for item in scripts.walk_revisions() if item.path.endswith("_source_dated_text_links.py"))
    previous = migration.down_revision
    assert isinstance(previous, str)
    _alembic("downgrade", previous)
    try:
        await _project_with_page(_KEY)
        await _execute(
            "UPDATE wiki_pages SET created_at = :at FROM wikis w JOIN projects p ON p.id = w.project_id "
            "WHERE wiki_pages.wiki_id = w.id AND p.key = :key",
            at=_SOURCE,
            key=_KEY,
        )
        await _link(_KEY, "wiki_link", "planning", resolved=False)
        await _execute(
            "UPDATE entity_links SET created_at = :at FROM projects p WHERE source_project_id = p.id AND p.key = :key",
            at=_WRITTEN,
            key=_KEY,
        )
        _alembic("upgrade", migration.revision)
        assert await _dates() == [(_SOURCE,)]
        _alembic("downgrade", previous)
        assert await _dates() == [(_WRITTEN,)]
    finally:
        await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
        _alembic("upgrade", "head")
