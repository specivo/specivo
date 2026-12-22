"""Migration 0171: the search impressions table, and its downgrade.

Downgrade to 0170 drops the table (with its rows: impressions are a log with a
short retention, nothing else points at them); upgrade creates it again with its
indexes and checks. Runs Alembic in a subprocess against the test database
(``serial``); the upgrade always ends at head, even when an assertion fails.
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


async def _scalar(sql: str) -> object:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql))).scalar()
    finally:
        await engine.dispose()


async def test_downgrade_drops_and_upgrade_recreates_the_table() -> None:
    try:
        _alembic("downgrade", "0170")
        assert await _scalar("SELECT to_regclass('public.search_impressions')") is None
        _alembic("upgrade", "0171")
        assert await _scalar("SELECT to_regclass('public.search_impressions')") is not None
        indexes = await _scalar(
            "SELECT array_agg(indexname ORDER BY indexname) FROM pg_indexes WHERE tablename = 'search_impressions'"
        )
        expected = ["ix_search_impressions_occurred_at", "ix_search_impressions_user_id", "search_impressions_pkey"]
        assert indexes == expected
        on_delete = await _scalar(
            "SELECT confdeltype::text FROM pg_constraint"
            " WHERE conrelid = 'search_impressions'::regclass AND contype = 'f'"
        )
        assert on_delete == "c"  # ON DELETE CASCADE: deleting a user deletes their searches
    finally:
        _alembic("upgrade", "head")
