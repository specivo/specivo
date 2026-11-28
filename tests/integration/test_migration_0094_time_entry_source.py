"""Migration 0094 adds how a time entry was written (source, API key, agent session), and round-trips.

After the upgrade ``time_entries`` has ``source`` (``NOT NULL``, default
``manual``, so existing rows read as written by hand; a check constraint on
the four values), and ``api_key_id`` / ``agent_session_id``, nullable foreign
keys that become ``NULL`` when the key or session is deleted, each with a
partial index. The downgrade drops them again.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0094_time_entry_source.py"


def _revisions() -> tuple[str, str]:
    source = _MIGRATION.read_text(encoding="utf-8")
    revision = re.search(r'^revision = "([^"]+)"', source, re.M)
    down = re.search(r'^down_revision = "([^"]+)"', source, re.M)
    assert revision and down
    return revision.group(1), down.group(1)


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


async def _rows(sql: str) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(sql))).all())
    finally:
        await engine.dispose()


async def _columns(table: str) -> set[str]:
    return {
        r[0] for r in await _rows(f"SELECT column_name FROM information_schema.columns WHERE table_name = '{table}'")
    }


async def _indexes(table: str) -> dict[str, str]:
    return dict(await _rows(f"SELECT indexname, indexdef FROM pg_indexes WHERE tablename = '{table}'"))


async def _deletes(table: str) -> dict[str, str]:
    return dict(
        await _rows(
            "SELECT a.attname, c.confdeltype::text FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
            f"WHERE c.conrelid = '{table}'::regclass AND c.contype = 'f'"
        )
    )


async def _column(table: str, column: str) -> tuple[str, str, str | None]:
    rows = await _rows(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        f"WHERE table_name = '{table}' AND column_name = '{column}'"
    )
    assert rows, f"{table}.{column} is missing"
    return rows[0][0], rows[0][1], rows[0][2]


async def test_the_source_columns_are_added_and_the_downgrade_round_trips() -> None:
    revision, down = _revisions()
    added = {"source", "api_key_id", "agent_session_id"}
    try:
        _alembic("downgrade", down)
        assert not added & await _columns("time_entries")

        _alembic("upgrade", revision)
        assert added <= await _columns("time_entries")
        data_type, nullable, default = await _column("time_entries", "source")
        assert (data_type, nullable) == ("character varying", "NO")
        assert default is not None and "'manual'" in default
        assert await _column("time_entries", "api_key_id") == ("bigint", "YES", None)
        assert await _column("time_entries", "agent_session_id") == ("integer", "YES", None)

        check = await _rows(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_time_entries_source'"
        )
        for value in ("manual", "api", "mcp", "import"):
            assert f"'{value}'" in check[0][0]

        # n = SET NULL
        deletes = await _deletes("time_entries")
        assert deletes["api_key_id"] == "n" and deletes["agent_session_id"] == "n"

        indexes = await _indexes("time_entries")
        assert "api_key_id IS NOT NULL" in indexes["ix_time_entries_api_key_id"]
        assert "agent_session_id IS NOT NULL" in indexes["ix_time_entries_agent_session_id"]

        _alembic("downgrade", down)
        assert not added & await _columns("time_entries")
        assert not await _rows("SELECT 1 FROM pg_constraint WHERE conname = 'ck_time_entries_source'")
    finally:
        _alembic("upgrade", "head")
