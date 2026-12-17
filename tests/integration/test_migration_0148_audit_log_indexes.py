"""Migration 0148: the audit log's time and login indexes, built partition by partition.

Upgrade creates them on the partitioned parent, valid, with an index on every
partition; downgrade drops them with their partitions' indexes; an upgrade
interrupted half-way finishes on a re-run, whether it left a partition's index
attached, built but not attached, or invalid (a cancelled concurrent build).
Runs Alembic in a subprocess against the test database, so it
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
_HINT = "ix_security_audit_login_hint"
_ALL = (_TIME, _LOGIN, _HINT)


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
        f" WHERE c.relname IN ('{_TIME}', '{_LOGIN}', '{_HINT}')"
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
        assert (
            await _execute(
                "SELECT relname FROM pg_class WHERE relname ~ '_(created_at_id|target_login|login_hint)_idx$'"
            )
            == []
        )

        _alembic("upgrade", "0148")
        state = await _state()
        assert all(state[name][0] and state[name][2] == partitions for name in _ALL), state
        assert "(created_at DESC, id DESC)" in state[_TIME][1]
        assert "lower((details ->> 'target_login'::text))" in state[_LOGIN][1]
        assert "WHERE ((details ->> 'target_login'::text) IS NOT NULL)" in state[_LOGIN][1]
        assert "lower((details ->> 'login_hint'::text))" in state[_HINT][1]
        assert "WHERE ((event_type)::text = 'login_failure'::text)" in state[_HINT][1]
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
        assert all(state[name][0] and state[name][2] == partitions for name in _ALL), state
    finally:
        _alembic("upgrade", "head")


async def test_a_partition_index_built_but_not_attached_is_attached() -> None:
    partitions = await _partition_count()
    _alembic("downgrade", "0147")
    try:
        await _execute(f"CREATE INDEX {_TIME} ON ONLY security_audit_logs (created_at DESC, id DESC)")
        await _execute(
            "CREATE INDEX security_audit_logs_default_created_at_id_idx"
            " ON security_audit_logs_default (created_at DESC, id DESC)"
        )

        _alembic("upgrade", "0148")
        state = await _state()
        assert state[_TIME][0] and state[_TIME][2] == partitions
        [(parent,)] = await _execute(
            "SELECT i.inhparent::regclass::text FROM pg_inherits i"
            " WHERE i.inhrelid = 'security_audit_logs_default_created_at_id_idx'::regclass"
        )
        assert parent == _TIME
    finally:
        _alembic("upgrade", "head")


async def test_an_invalid_partition_index_left_by_a_cancelled_build_is_built_again() -> None:
    partitions = await _partition_count()
    _alembic("downgrade", "0147")
    try:
        # A concurrent build that fails leaves its index behind, invalid: a unique build over duplicates does.
        for _ in range(2):
            await _execute(
                "INSERT INTO security_audit_logs_default (event_type, details, created_at)"
                " VALUES ('sessions_revoked', '{\"migration_0148\": true}', '1985-01-01')"
            )
        with pytest.raises(Exception, match="could not create unique index"):
            await _execute(
                "CREATE UNIQUE INDEX CONCURRENTLY security_audit_logs_default_created_at_id_idx"
                " ON security_audit_logs_default (event_type)"
            )
        [(valid,)] = await _execute(
            "SELECT indisvalid FROM pg_index"
            " WHERE indexrelid = 'security_audit_logs_default_created_at_id_idx'::regclass"
        )
        assert valid is False

        _alembic("upgrade", "0148")
        state = await _state()
        assert state[_TIME][0] and state[_TIME][2] == partitions
        [(definition,)] = await _execute(
            "SELECT pg_get_indexdef('security_audit_logs_default_created_at_id_idx'::regclass)"
        )
        assert "(created_at DESC, id DESC)" in definition
    finally:
        await _execute("DELETE FROM security_audit_logs_default WHERE details ? 'migration_0148'")
        _alembic("upgrade", "head")
