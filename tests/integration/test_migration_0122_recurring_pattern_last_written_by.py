"""Migration 0122 adds ``recurring_patterns.last_written_by_id`` and its partial index.

The column is nullable with ``ON DELETE SET NULL`` and no backfill: a pattern
saved before the upgrade keeps NULL. The downgrade drops the index and the
column; a second upgrade adds them again.

Runs Alembic in a subprocess against the test database (``serial``). The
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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0122_recurring_pattern_last_written_by.py"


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


async def _shape() -> tuple[list, list, list]:
    """The column (nullability), its foreign key's delete rule, and the index's predicate."""
    column = await _execute(
        "SELECT is_nullable FROM information_schema.columns"
        " WHERE table_name = 'recurring_patterns' AND column_name = 'last_written_by_id'"
    )
    foreign_key = await _execute(
        "SELECT c.confdeltype::text, c.confrelid::regclass::text FROM pg_constraint c"
        " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)"
        " WHERE c.conrelid = 'recurring_patterns'::regclass AND c.contype = 'f'"
        " AND a.attname = 'last_written_by_id'"
    )
    index = await _execute(
        "SELECT indexdef FROM pg_indexes"
        " WHERE tablename = 'recurring_patterns' AND indexname = 'ix_recurring_patterns_last_written_by_id'"
    )
    return column, foreign_key, index


async def _assert_present() -> None:
    column, foreign_key, index = await _shape()
    assert column == [("YES",)]
    assert foreign_key == [("n", "users")]
    [(definition,)] = index
    assert "WHERE (last_written_by_id IS NOT NULL)" in definition


async def test_upgrade_adds_the_column_and_downgrade_drops_it() -> None:
    revision, down = _revisions()
    try:
        _alembic("upgrade", revision)
        await _assert_present()

        _alembic("downgrade", down)
        assert await _shape() == ([], [], [])

        _alembic("upgrade", revision)
        await _assert_present()
    finally:
        _alembic("upgrade", "head")
