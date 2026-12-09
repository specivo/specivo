"""Migration 0135 indexes every calendar feed by its owner; the downgrade puts the partial index back.

Runs Alembic in a subprocess against the test database, so it is marked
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


async def _user_index() -> str:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            return (
                await conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes"
                        " WHERE tablename = 'calendar_feeds' AND indexname = 'ix_calendar_feeds_user_id'"
                    )
                )
            ).scalar_one()
    finally:
        await engine.dispose()


async def test_upgrade_indexes_every_feed_and_downgrade_restores_the_partial_index() -> None:
    try:
        _alembic("downgrade", "0134")
        assert (await _user_index()).endswith("(user_id) WHERE (revoked_at IS NULL)")

        _alembic("upgrade", "0135")
        assert (await _user_index()).endswith("USING btree (user_id)")

        _alembic("downgrade", "0134")
        assert "WHERE (revoked_at IS NULL)" in await _user_index()
    finally:
        _alembic("upgrade", "head")
    assert "WHERE" not in await _user_index()
