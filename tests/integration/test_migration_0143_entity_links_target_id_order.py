"""Migration 0143: text links are indexed by (target, id) instead of by target alone.

A link seeded at 0142 keeps its row through the upgrade and the downgrade;
the downgrade restores the single-column indexes. Runs Alembic in a
subprocess against the test database, so it changes schema shared by every
test and is marked ``serial``. The upgrade always ends at head, even when an
assertion fails half-way.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OLD = {"ix_entity_links_target_issue_id", "ix_entity_links_target_wiki_page_id"}
_NEW = {"ix_entity_links_target_issue_id_id", "ix_entity_links_target_wiki_page_id_id"}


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


async def _indexes() -> dict[str, str]:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            rows = await conn.execute(
                text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'entity_links'")
            )
            return {name: definition for name, definition in rows}
    finally:
        await engine.dispose()


async def test_target_indexes_carry_the_id_and_come_back_on_downgrade() -> None:
    _alembic("downgrade", "0142")
    try:
        before = await _indexes()
        assert _OLD <= before.keys()
        assert not _NEW & before.keys()

        _alembic("upgrade", "0143")
        after = await _indexes()
        assert _NEW <= after.keys()
        assert not _OLD & after.keys()
        assert "(target_issue_id, id)" in after["ix_entity_links_target_issue_id_id"]
        assert "(target_wiki_page_id, id)" in after["ix_entity_links_target_wiki_page_id_id"]

        _alembic("downgrade", "0142")
        assert _OLD <= (await _indexes()).keys()
    finally:
        _alembic("upgrade", "head")
