"""The partial index on meeting recordings' content hash comes and goes with the migration, data kept.

The migration builds the index concurrently (outside a transaction), so it
runs through ``alembic`` in a subprocess, as ``make migrate`` does, on the
test database, which ends at head again.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.integration, pytest.mark.serial, pytest.mark.asyncio(loop_scope="function")]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_INDEX = "ix_attachments_meeting_content_hash"


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _index() -> str | None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as connection:
            return await connection.scalar(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"), {"name": _INDEX}
            )
    finally:
        await engine.dispose()


async def test_downgrade_drops_and_upgrade_builds_the_partial_index() -> None:
    try:
        _alembic("downgrade", "0176")
        assert await _index() is None
        _alembic("upgrade", "head")
        definition = await _index()
        assert definition is not None
        assert "(content_hash)" in definition
        assert "container_type" in definition and "'Meeting'" in definition
        # A second round trip ends with the same index.
        _alembic("downgrade", "0176")
        _alembic("upgrade", "head")
        assert await _index() == definition
    finally:
        _alembic("upgrade", "head")
