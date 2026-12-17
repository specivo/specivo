"""Migration 0153: search chunks get a content hash, and their index order becomes deferrable.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails.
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


async def _scalar(sql: str):
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql))).scalar()
    finally:
        await engine.dispose()


async def _execute(sql: str) -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            await conn.execute(text(sql))
    finally:
        await engine.dispose()


async def _state() -> tuple[bool, bool | None, bool | None]:
    """Whether ``content_hash`` exists, and ``uq_search_chunk``'s (deferrable, unique-index) flags."""
    has_column = await _scalar(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns"
        " WHERE table_name = 'search_chunks' AND column_name = 'content_hash')"
    )
    deferrable = await _scalar("SELECT condeferrable FROM pg_constraint WHERE conname = 'uq_search_chunk'")
    unique = await _scalar(
        "SELECT x.indisunique FROM pg_index x JOIN pg_class c ON c.oid = x.indexrelid"
        " WHERE c.relname = 'uq_search_chunk'"
    )
    return bool(has_column), deferrable, unique


async def test_upgrade_and_downgrade() -> None:
    _alembic("downgrade", "0152")
    try:
        assert await _state() == (False, False, True)
        _alembic("upgrade", "0153")
        assert await _state() == (True, True, True)
        assert await _scalar("SELECT condeferred FROM pg_constraint WHERE conname = 'uq_search_chunk'") is False, (
            "checked at the end of each statement, not at commit"
        )
        _alembic("downgrade", "0152")
        assert await _state() == (False, False, True)
    finally:
        _alembic("upgrade", "head")


async def test_an_invalid_index_left_by_a_cancelled_build_is_built_again() -> None:
    _alembic("downgrade", "0152")
    try:
        await _execute("CREATE UNIQUE INDEX uq_search_chunk_deferrable ON search_chunks (source_id, chunk_index)")
        await _execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'uq_search_chunk_deferrable'::regclass"
        )
        _alembic("upgrade", "0153")
        assert await _state() == (True, True, True)
        assert await _scalar("SELECT to_regclass('uq_search_chunk_deferrable') IS NULL") is True
        # Running the upgrade's statements again changes nothing.
        _alembic("downgrade", "0152")
        _alembic("upgrade", "0153")
        assert await _state() == (True, True, True)
    finally:
        _alembic("upgrade", "head")
