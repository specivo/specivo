"""Migration 0109: the reporter API key columns become ``bigint``, and the downgrade restores ``integer``.

At 0108 both ``reporter_api_key_id`` columns are ``integer``; after the upgrade
they are ``bigint`` and still reference ``api_keys.id``. The downgrade gives
``integer`` back with the foreign keys kept; upgrading again gives the 0109
shape back.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way.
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
_TABLES = ("ai_usage_entries", "agent_work_activities")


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


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _column_types() -> dict[str, str]:
    rows = await _execute(
        "SELECT table_name, data_type FROM information_schema.columns "
        "WHERE column_name = 'reporter_api_key_id' AND table_name = ANY(:tables)",
        tables=list(_TABLES),
    )
    return {str(table): str(kind) for table, kind in rows}


async def _api_key_fk_tables() -> set[str]:
    rows = await _execute(
        "SELECT c.conrelid::regclass::text FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
        "WHERE c.contype = 'f' AND c.confrelid = 'api_keys'::regclass "
        "AND a.attname = 'reporter_api_key_id' AND c.conrelid::regclass::text = ANY(:tables)",
        tables=list(_TABLES),
    )
    return {str(table) for (table,) in rows}


async def _assert_shape(kind: str) -> None:
    assert await _column_types() == dict.fromkeys(_TABLES, kind)
    assert await _api_key_fk_tables() == set(_TABLES)


async def test_upgrade_widens_and_downgrade_restores() -> None:
    try:
        _alembic("downgrade", "0108")
        await _assert_shape("integer")

        _alembic("upgrade", "0109")
        await _assert_shape("bigint")

        _alembic("downgrade", "0108")
        await _assert_shape("integer")

        _alembic("upgrade", "0109")
        await _assert_shape("bigint")
    finally:
        _alembic("upgrade", "head")
