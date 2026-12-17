"""Migration 0151: the partial date indexes on issues come with the upgrade and go with the downgrade.

An upgrade that finds an invalid index (what a cancelled concurrent build
leaves) builds it again. Runs Alembic in a subprocess against the test
database, so it changes schema shared by every test and is marked
``serial``. The upgrade always ends at head, even when an assertion fails.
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
_START = "ix_issues_project_start_date"
_DUE = "ix_issues_project_due_date"
_STATUS = "ix_issues_project_dated_status"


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
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql))
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _state() -> dict[str, tuple[bool, str]]:
    rows = await _execute(
        "SELECT c.relname, x.indisvalid, pg_get_indexdef(c.oid) FROM pg_class c"
        f" JOIN pg_index x ON x.indexrelid = c.oid WHERE c.relname IN ('{_START}', '{_DUE}', '{_STATUS}')"
    )
    return {name: (valid, definition) for name, valid, definition in rows}


async def test_indexes_come_with_the_upgrade_and_go_with_the_downgrade() -> None:
    _alembic("downgrade", "0150")
    try:
        assert await _state() == {}
        _alembic("upgrade", "0151")
        state = await _state()
        assert state[_START][0] and state[_DUE][0] and state[_STATUS][0], state
        assert "(project_id, start_date) WHERE (start_date IS NOT NULL)" in state[_START][1]
        assert "(project_id, due_date) WHERE (due_date IS NOT NULL)" in state[_DUE][1]
        assert "(project_id, status_id) WHERE ((start_date IS NOT NULL) OR (due_date IS NOT NULL))" in state[_STATUS][1]
    finally:
        _alembic("upgrade", "head")


async def test_an_invalid_index_left_by_a_cancelled_build_is_built_again() -> None:
    _alembic("downgrade", "0150")
    try:
        await _execute(f"CREATE INDEX {_START} ON issues (project_id, start_date) WHERE start_date IS NOT NULL")
        # What a cancelled CREATE INDEX CONCURRENTLY leaves behind: the index, marked invalid.
        await _execute(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{_START}'::regclass")
        assert (await _state())[_START][0] is False

        _alembic("upgrade", "0151")
        state = await _state()
        assert state[_START][0] and state[_DUE][0] and state[_STATUS][0], state
    finally:
        _alembic("upgrade", "head")
