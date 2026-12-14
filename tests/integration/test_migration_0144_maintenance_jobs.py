"""Migration 0144: the ``maintenance_jobs`` and ``link_source_digests`` tables come and go.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way.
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
_TABLES = {"maintenance_jobs", "link_source_digests"}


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


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(:names)", names=list(_TABLES)
    )
    return {row[0] for row in rows}


async def test_tables_are_created_and_dropped() -> None:
    _alembic("downgrade", "0143")
    try:
        assert await _tables() == set()

        _alembic("upgrade", "0144")
        assert await _tables() == _TABLES
        await _execute(
            "INSERT INTO maintenance_jobs (job, scope, state, cursor) VALUES ('m144', 'instance', 'running', :c)",
            c='{"last_id": 5}',
        )
        [(state, processed, attempts, cursor)] = await _execute(
            "SELECT state, processed, attempts, cursor FROM maintenance_jobs WHERE job = 'm144'"
        )
        assert (state, processed, attempts, cursor) == ("running", 0, 1, {"last_id": 5})
        with pytest.raises(Exception, match="ck_maintenance_jobs_state"):
            await _execute("INSERT INTO maintenance_jobs (job, scope, state) VALUES ('m144', 'x', 'paused')")
        await _execute(
            "INSERT INTO link_source_digests (source_type, source_id, digest) VALUES ('issue', 1, :d)", d=b"\x00" * 16
        )
        [(dropped, built)] = await _execute(
            "SELECT has_dropped_candidates, built_at IS NOT NULL FROM link_source_digests WHERE source_id = 1"
        )
        assert (dropped, built) == (False, True)

        _alembic("downgrade", "0143")
        assert await _tables() == set()
    finally:
        _alembic("upgrade", "head")
