"""Migration 0154: the dropped indexes go with the upgrade and come back with the downgrade.

The added indexes come with the upgrade and go with the downgrade, the four
made partial switch shape both ways, and an upgrade run again on a half-done
schema (an index already partial, an invalid one a cancelled build left)
finishes it. Runs Alembic in a subprocess against the test database, so it
changes schema shared by every test and is marked ``serial``. The upgrade
always ends at head, even when an assertion fails.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _migration() -> ModuleType:
    path = _REPO_ROOT / "alembic" / "versions" / "0154_index_housekeeping.py"
    spec = importlib.util.spec_from_file_location("migration_0154", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_M = _migration()
_ADDED = {name for name, _table, _body in _M._ADDED}
_DROPPED = {name for name, _table, _body in _M._DROPPED}
_PARTIAL = {name for name, *_rest in _M._PARTIAL}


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


async def _state() -> dict[str, tuple[bool, bool]]:
    """``name -> (valid, partial)`` of every index the migration touches that exists."""
    names = ", ".join(f"'{name}'" for name in _ADDED | _DROPPED | _PARTIAL)
    rows = await _execute(
        "SELECT c.relname, x.indisvalid, x.indpred IS NOT NULL FROM pg_class c"
        f" JOIN pg_index x ON x.indexrelid = c.oid WHERE c.relname IN ({names})"
    )
    return {name: (valid, partial) for name, valid, partial in rows}


async def test_the_upgrade_drops_adds_and_narrows_and_the_downgrade_undoes_it() -> None:
    _alembic("downgrade", "0153")
    try:
        before = await _state()
        assert set(before) == _DROPPED | _PARTIAL
        assert all(valid for valid, _partial in before.values())
        assert not any(before[name][1] for name in _PARTIAL)

        _alembic("upgrade", "0154")
        after = await _state()
        assert set(after) == _ADDED | _PARTIAL
        assert all(valid for valid, _partial in after.values())
        assert all(after[name][1] for name in _PARTIAL)
    finally:
        _alembic("upgrade", "head")


async def test_an_upgrade_run_again_on_a_half_done_schema_finishes_it() -> None:
    added = "ix_ai_usage_entries_subscription_date"
    _alembic("downgrade", "0153")
    try:
        # One index already partial, one added index left invalid by a cancelled build.
        await _execute("DROP INDEX ix_journals_reply_to_id")
        await _execute("CREATE INDEX ix_journals_reply_to_id ON journals (reply_to_id) WHERE reply_to_id IS NOT NULL")
        await _execute(
            f"CREATE INDEX {added} ON ai_usage_entries (subscription_id, usage_date) WHERE subscription_id IS NOT NULL"
        )
        await _execute(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{added}'::regclass")

        _alembic("upgrade", "0154")
        after = await _state()
        assert set(after) == _ADDED | _PARTIAL
        assert all(valid for valid, _partial in after.values())
        assert after["ix_journals_reply_to_id"] == (True, True)
    finally:
        _alembic("upgrade", "head")
