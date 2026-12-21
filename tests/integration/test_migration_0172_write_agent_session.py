"""Migration 0172: the agent session column of history entries, wiki versions and issues, and its downgrade.

Downgrade to 0171 drops the three columns and the wiki version's person; upgrade
adds them again, nullable, the session with no foreign key and no index (the
trail reads start from the written row), the person with its foreign key.
Runs Alembic in a subprocess against the test database (``serial``); the
upgrade always ends at head, even when an assertion fails.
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
    "SELECT array_agg(table_name::text || ':' || is_nullable ORDER BY table_name) FROM information_schema.columns"
    " WHERE column_name = 'agent_session_id' AND table_name IN ('journals', 'wiki_contents', 'issues')"
)

_PERSON = (
    "SELECT is_nullable FROM information_schema.columns"
    " WHERE table_name = 'wiki_contents' AND column_name = 'on_behalf_of_id'"
)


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


async def test_downgrade_drops_and_upgrade_adds_the_columns() -> None:
    try:
        _alembic("downgrade", "0171")
        assert await _scalar(_COLUMNS) is None
        assert await _scalar(_PERSON) is None
        _alembic("upgrade", "0172")
        assert await _scalar(_COLUMNS) == ["issues:YES", "journals:YES", "wiki_contents:YES"]
        constraints = await _scalar(
            "SELECT count(*) FROM pg_constraint c JOIN pg_attribute a"
            " ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)"
            " WHERE a.attname = 'agent_session_id' AND c.contype = 'f'"
            " AND c.conrelid::regclass::text IN ('journals', 'wiki_contents', 'issues')"
        )
        assert constraints == 0
        person = await _scalar(
            "SELECT confdeltype::text FROM pg_constraint WHERE conname = 'wiki_contents_on_behalf_of_id_fkey'"
        )
        assert person == "n"  # ON DELETE SET NULL
    finally:
        _alembic("upgrade", "head")
