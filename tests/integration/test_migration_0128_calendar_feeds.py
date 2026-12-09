"""Migration 0128 creates ``calendar_feeds``; the downgrade drops it, and a second upgrade creates it again.

Checks the shape a feed relies on: the unique token hash, the scope checks,
the owner's and the project's ``ON DELETE CASCADE``, and the partial indexes.
Runs Alembic in a subprocess against the test database (``serial``); the
upgrade always ends at head, even when an assertion fails half-way.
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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0128_calendar_feeds.py"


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


async def _execute(sql: str) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(sql))).all())
    finally:
        await engine.dispose()


async def _table() -> list:
    return await _execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'calendar_feeds'")


async def _assert_present() -> None:
    constraints = dict(
        await _execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conrelid = 'calendar_feeds'::regclass ORDER BY conname"
        )
    )
    assert "UNIQUE (token_hash)" in constraints["uq_calendar_feeds_token_hash"]
    assert "'me'" in constraints["ck_calendar_feeds_scope"] and "'project'" in constraints["ck_calendar_feeds_scope"]
    assert "project_id IS NOT NULL" in constraints["ck_calendar_feeds_scope_project"]
    deletes = dict(
        await _execute(
            "SELECT c.confrelid::regclass::text, c.confdeltype::text FROM pg_constraint c"
            " WHERE c.conrelid = 'calendar_feeds'::regclass AND c.contype = 'f'"
        )
    )
    assert deletes == {"users": "c", "projects": "c"}
    indexes = dict(await _execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'calendar_feeds'"))
    assert "WHERE (revoked_at IS NULL)" in indexes["ix_calendar_feeds_user_id"]
    assert "WHERE (project_id IS NOT NULL)" in indexes["ix_calendar_feeds_project_id"]


async def test_upgrade_creates_the_table_and_downgrade_drops_it() -> None:
    revision, down = _revisions()
    try:
        # From head: later revisions change these indexes (0135), so step down to this one first.
        _alembic("downgrade", revision)
        await _assert_present()

        _alembic("downgrade", down)
        assert await _table() == []

        _alembic("upgrade", revision)
        await _assert_present()
    finally:
        _alembic("upgrade", "head")
