"""Migration 0167: maintenance job rows record who started the run and with which options.

Upgrade adds ``requested_by_id`` (cleared when the account is deleted) and ``run_options``
(``{}`` on the rows already there); downgrade drops both. Runs Alembic in a subprocess against
the test database, so it changes schema shared by every test and is marked ``serial``. The
upgrade always ends at head, even when an assertion fails half-way.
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
_JOB = "mig0167_job"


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
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = 'maintenance_jobs' AND column_name IN ('requested_by_id', 'run_options')"
    )
    return {name for (name,) in rows}


async def test_existing_rows_get_empty_options_and_the_downgrade_drops_the_columns() -> None:
    _alembic("downgrade", "0166")
    try:
        assert await _columns() == set()
        await _execute(
            "INSERT INTO maintenance_jobs (job, scope, state) VALUES (:job, 'instance', 'done') ON CONFLICT DO NOTHING",
            job=_JOB,
        )
        _alembic("upgrade", "0167")

        assert await _columns() == {"requested_by_id", "run_options"}
        assert await _execute(
            "SELECT requested_by_id, run_options FROM maintenance_jobs WHERE job = :job", job=_JOB
        ) == [(None, {})]
        rule = await _execute(
            "SELECT confdeltype::text FROM pg_constraint WHERE conname = 'fk_maintenance_jobs_requested_by_id_users'"
        )
        assert rule == [("n",)]  # ON DELETE SET NULL

        _alembic("downgrade", "0166")
        assert await _columns() == set()
    finally:
        _alembic("upgrade", "head")
        await _execute("DELETE FROM maintenance_jobs WHERE job = :job", job=_JOB)
