"""Migration 0108: the schema matches the models, and the downgrade restores what was there.

Seeded at 0107 with an external system whose ``is_active`` is ``NULL``. After
the upgrade the two API key columns are ``bigint``, ``is_active`` is ``NOT NULL``
and the row reads ``true``, and the three unused indexes are gone. The downgrade
restores the ``integer`` columns, the nullable flag and the indexes; upgrading
again gives the 0108 shape back.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. The row it inserts is committed for real
and deleted at the end.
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
_SYSTEM = "m108-external-system"
_INDEXES = ("idx_wiki_contents_page_version", "ix_attachments_content_hash", "ix_attachments_metadata_gin")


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
        "WHERE column_name = 'api_key_id' AND table_name IN ('journals', 'agent_sessions')"
    )
    return {str(table): str(kind) for table, kind in rows}


async def _is_active_column() -> tuple[str, str | None]:
    [(nullable, default)] = await _execute(
        "SELECT is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'external_systems' AND column_name = 'is_active'"
    )
    return str(nullable), default


async def _indexes() -> set[str]:
    rows = await _execute("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:names)", names=list(_INDEXES))
    return {str(name) for (name,) in rows}


async def _is_active() -> bool | None:
    [(value,)] = await _execute("SELECT is_active FROM external_systems WHERE name = :name", name=_SYSTEM)
    return value


async def _assert_0108_shape() -> None:
    assert await _column_types() == {"journals": "bigint", "agent_sessions": "bigint"}
    assert await _is_active_column() == ("NO", "true")
    assert await _indexes() == set()


async def test_upgrade_matches_models_and_downgrade_restores() -> None:
    try:
        _alembic("downgrade", "0107")
        assert await _column_types() == {"journals": "integer", "agent_sessions": "integer"}
        assert await _is_active_column() == ("YES", None)
        assert await _indexes() == set(_INDEXES)
        await _execute(
            "INSERT INTO external_systems (system_type, name, config, is_active) VALUES ('github', :name, '{}', NULL)",
            name=_SYSTEM,
        )

        _alembic("upgrade", "0108")
        await _assert_0108_shape()
        assert await _is_active() is True

        _alembic("downgrade", "0107")
        assert await _column_types() == {"journals": "integer", "agent_sessions": "integer"}
        assert await _is_active_column() == ("YES", None)
        assert await _indexes() == set(_INDEXES)
        assert await _is_active() is True

        _alembic("upgrade", "0108")
        await _assert_0108_shape()
    finally:
        try:
            _alembic("upgrade", "head")
        finally:
            await _execute("DELETE FROM external_systems WHERE name = :name", name=_SYSTEM)
