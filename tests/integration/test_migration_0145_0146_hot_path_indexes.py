"""Migrations 0145 and 0146: the journal feed index and the issue subject trigram index.

Upgrade creates both, downgrade drops both, and an index an operator built
beforehand with ``CREATE INDEX CONCURRENTLY`` under the same name is kept by
the upgrade instead of failing it. Runs Alembic in a subprocess against the
test database, so it changes schema shared by every test and is marked
``serial``. The upgrade always ends at head, even when an assertion fails
half-way.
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
_JOURNALS = "ix_journals_created_at_id"
_SUBJECTS = "ix_issues_subject_trgm"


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


async def _execute(sql: str, *, autocommit: bool = False) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        if autocommit:
            engine = engine.execution_options(isolation_level="AUTOCOMMIT")
        async with engine.connect() as conn:
            result = await conn.execute(text(sql))
            rows = list(result.all()) if result.returns_rows else []
            await conn.commit()
            return rows
    finally:
        await engine.dispose()


async def _indexes() -> dict[str, str]:
    rows = await _execute(
        f"SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN ('{_JOURNALS}', '{_SUBJECTS}')"
    )
    return {name: definition for name, definition in rows}


async def test_indexes_come_with_the_upgrade_and_go_with_the_downgrade() -> None:
    _alembic("downgrade", "0144")
    try:
        assert await _indexes() == {}

        _alembic("upgrade", "0146")
        indexes = await _indexes()
        assert "(created_at DESC, id DESC)" in indexes[_JOURNALS]
        assert "gin (subject gin_trgm_ops)" in indexes[_SUBJECTS]

        _alembic("downgrade", "0145")
        assert set(await _indexes()) == {_JOURNALS}
        _alembic("downgrade", "0144")
        assert await _indexes() == {}
    finally:
        _alembic("upgrade", "head")


async def test_an_index_built_concurrently_beforehand_is_kept() -> None:
    _alembic("downgrade", "0144")
    try:
        await _execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_JOURNALS} ON journals (created_at DESC, id DESC)",
            autocommit=True,
        )
        await _execute(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_SUBJECTS} ON issues USING gin (subject gin_trgm_ops)",
            autocommit=True,
        )
        _alembic("upgrade", "0146")
        assert set(await _indexes()) == {_JOURNALS, _SUBJECTS}
    finally:
        _alembic("upgrade", "head")
