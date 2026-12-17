"""Migration 0148: the audit log's time index and former-login index, built partition by partition.

Upgrade creates both on the partitioned parent, valid, with an index on every
partition; downgrade drops them with their partitions' indexes; an upgrade
interrupted half-way (the parent index and some partitions' done) finishes on
a re-run. Runs Alembic in a subprocess against the test database, so it
changes schema shared by every test and is marked ``serial``. The upgrade
always ends at head, even when an assertion fails half-way.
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
_TIME = "ix_security_audit_created_at_id"
_LOGIN = "ix_security_audit_target_login"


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


async def _state() -> dict[str, tuple[bool, str, int]]:
    """Each parent index: (valid, definition, number of partitions whose index is attached)."""
    rows = await _execute(
        "SELECT c.relname, x.indisvalid, pg_get_indexdef(c.oid),"
        " (SELECT count(*) FROM pg_inherits i WHERE i.inhparent = c.oid)"
        " FROM pg_class c JOIN pg_index x ON x.indexrelid = c.oid"
        f" WHERE c.relname IN ('{_TIME}', '{_LOGIN}')"
    )
    return {name: (valid, definition, attached) for name, valid, definition, attached in rows}


async def _partition_count() -> int:
    [(count,)] = await _execute("SELECT count(*) FROM pg_inherits WHERE inhparent = 'security_audit_logs'::regclass")
    return int(count)


async def test_indexes_come_with_the_upgrade_and_go_with_the_downgrade() -> None:
    partitions = await _partition_count()
    _alembic("downgrade", "0147")
    try:
        assert await _state() == {}
        # No partition index is left behind either.
        assert await _execute("SELECT relname FROM pg_class WHERE relname ~ '_(created_at_id|target_login)_idx$'") == []

        _alembic("upgrade", "0148")
        state = await _state()
        assert state[_TIME][0] and state[_LOGIN][0]
        assert "(created_at DESC, id DESC)" in state[_TIME][1]
        assert "lower((details ->> 'target_login'::text))" in state[_LOGIN][1]
        assert "WHERE ((details ->> 'target_login'::text) IS NOT NULL)" in state[_LOGIN][1]
        assert state[_TIME][2] == state[_LOGIN][2] == partitions
    finally:
        _alembic("upgrade", "head")


async def test_an_upgrade_interrupted_half_way_finishes_on_a_re_run() -> None:
    partitions = await _partition_count()
    _alembic("downgrade", "0147")
    try:
        # What a cancelled upgrade leaves: the parent index (invalid) and one partition's index, attached.
        await _execute(f"CREATE INDEX {_TIME} ON ONLY security_audit_logs (created_at DESC, id DESC)")
        await _execute(
            "CREATE INDEX security_audit_logs_default_created_at_id_idx"
            " ON security_audit_logs_default (created_at DESC, id DESC)"
        )
        await _execute(f"ALTER INDEX {_TIME} ATTACH PARTITION security_audit_logs_default_created_at_id_idx")
        assert (await _state())[_TIME][0] is (partitions == 1)

        _alembic("upgrade", "0148")
        state = await _state()
        assert state[_TIME][0] and state[_TIME][2] == partitions
        assert state[_LOGIN][0] and state[_LOGIN][2] == partitions
    finally:
        _alembic("upgrade", "head")
