"""Migration 0173: the project key refresh queue and counters, and their downgrade.

Downgrade to 0172 drops the request table and the two ``projects`` columns;
upgrade adds them again, existing projects with nothing pending and no failed
attempts. Runs Alembic in a subprocess against the test database (``serial``);
the upgrade always ends at head, even when an assertion fails.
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
_COLUMNS = (
    "SELECT array_agg(column_name::text || ':' || is_nullable ORDER BY column_name) FROM information_schema.columns"
    " WHERE table_name = 'projects' AND column_name LIKE 'links_key_refresh%'"
)
_TABLE = "SELECT to_regclass('project_key_refresh_requests')::text"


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


async def test_downgrade_drops_and_upgrade_adds_the_refresh_state() -> None:
    try:
        _alembic("downgrade", "0172")
        assert await _scalar(_COLUMNS) is None
        assert await _scalar(_TABLE) is None
        _alembic("upgrade", "0173")
        assert await _scalar(_COLUMNS) == ["links_key_refresh_at:YES", "links_key_refresh_attempts:NO"]
        assert await _scalar(_TABLE) == "project_key_refresh_requests"
        pending = await _scalar(
            "SELECT count(*) FROM projects WHERE links_key_refresh_at IS NOT NULL OR links_key_refresh_attempts <> 0"
        )
        assert pending == 0
    finally:
        _alembic("upgrade", "head")
