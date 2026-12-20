"""Migration 0167: every audit row gets an event id (UUIDv7 of its own time) and a schema version.

Upgrade fills the rows already there, in every partition, with an id whose time is the row's
``created_at``; new rows get one from the column default when they do not bring their own.
Downgrade drops both columns and the function. Runs Alembic in a subprocess against the test
database, so it changes schema shared by every test and is marked ``serial``. The upgrade always
ends at head, even when an assertion fails half-way.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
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


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


def _uuid7_millis(value: uuid.UUID) -> int:
    return value.int >> 80


async def _columns() -> set[str]:
    rows = await _execute(
        "SELECT column_name FROM information_schema.columns"
        " WHERE table_name = 'security_audit_logs' AND column_name IN ('event_id', 'schema_version')"
    )
    return {name for (name,) in rows}


async def test_existing_rows_are_filled_and_the_downgrade_drops_the_columns() -> None:
    marker = f"migration-0167-{uuid.uuid4().hex[:8]}"
    old = datetime(2004, 3, 5, 6, 7, 8, 123000, tzinfo=UTC)
    _alembic("downgrade", "0163")
    try:
        assert await _columns() == set()
        assert await _execute("SELECT to_regproc('specivo_uuid7')") == [(None,)]
        await _execute(
            "INSERT INTO security_audit_logs (event_type, details, request_id, created_at)"
            " VALUES ('login_failure', '{}', :marker, :old), ('login_failure', '{}', :marker, now())",
            marker=marker,
            old=old,
        )
        _alembic("upgrade", "0167")

        rows = await _execute(
            "SELECT event_id, schema_version, created_at FROM security_audit_logs"
            " WHERE request_id = :marker ORDER BY created_at",
            marker=marker,
        )
        assert len(rows) == 2
        for event_id, schema_version, created_at in rows:
            assert event_id.version == 7
            assert schema_version == 1
            assert abs(_uuid7_millis(event_id) - round(created_at.timestamp() * 1000)) <= 1
        assert rows[0][0] != rows[1][0]

        # A row inserted without an id gets one from the default, of the insert's time.
        await _execute(
            "INSERT INTO security_audit_logs (event_type, details, request_id) VALUES ('login_failure', '{}', :marker)",
            marker=marker,
        )
        [(nullable,)] = await _execute(
            "SELECT is_nullable FROM information_schema.columns"
            " WHERE table_name = 'security_audit_logs' AND column_name = 'event_id'"
        )
        assert nullable == "NO"
        [(missing,)] = await _execute(
            "SELECT count(*) FROM security_audit_logs WHERE request_id = :marker AND event_id IS NULL", marker=marker
        )
        assert missing == 0

        _alembic("downgrade", "0163")
        assert await _columns() == set()
        assert await _execute("SELECT to_regproc('specivo_uuid7')") == [(None,)]
    finally:
        _alembic("upgrade", "head")
        await _execute("DELETE FROM security_audit_logs WHERE request_id = :marker", marker=marker)
