"""Migration 0155: ``issue_ids`` with its function, trigger and missing-rows index; the credential time index.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. Rows written at 0154 come out
of the upgrade without the column (left to the backfill job, which is not
marked done); a row written after it gets the column from the trigger. The
partial index of the rows without it is valid on the parent and on every partition,
and the check of the migration and the backfill's probe read it; the downgrade takes
everything away and a second upgrade puts it back. Audit rows other tests left
are set aside first, so the table holds only the test's own rows. The upgrade
always ends at head, the rows the test wrote are deleted and the others are put
back, even when an assertion fails.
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
_MARKER = "migration-0155"
#: Where the audit rows of other tests wait while this one runs.
_STASH = "migration_0155_other_audit_rows"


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


async def _execute(sql: str, params: dict | None = None) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params or {})
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _insert(note: str) -> None:
    await _execute(
        "INSERT INTO security_audit_logs (event_type, details) VALUES ('resource_access', CAST(:d AS jsonb))",
        {"d": f'{{"marker": "{_MARKER}", "note": "{note}", "issue_id": 1700000001}}'},
    )


async def _column_of(note: str) -> list:
    return await _execute(
        "SELECT issue_ids FROM security_audit_logs WHERE details->>'marker' = :m AND details->>'note' = :n",
        {"m": _MARKER, "n": note},
    )


async def _missing_state() -> tuple[bool | None, int, int]:
    """(parent index valid, partitions, partitions with a valid attached index)."""
    parent = await _execute(
        "SELECT x.indisvalid FROM pg_index x WHERE x.indexrelid = to_regclass('ix_security_audit_issue_ids_missing')"
    )
    partitions = await _execute("SELECT count(*) FROM pg_inherits WHERE inhparent = 'security_audit_logs'::regclass")
    covered = await _execute(
        "SELECT count(*) FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
        " WHERE i.inhparent = to_regclass('ix_security_audit_issue_ids_missing') AND x.indisvalid"
    )
    return (parent[0][0] if parent else None), partitions[0][0], covered[0][0] if parent else 0


async def _exists(sql: str) -> bool:
    return bool((await _execute(f"SELECT {sql}"))[0][0])


async def _schema() -> dict[str, bool]:
    return {
        "column": await _exists(
            "EXISTS (SELECT 1 FROM information_schema.columns"
            " WHERE table_name = 'security_audit_logs' AND column_name = 'issue_ids')"
        ),
        "function": await _exists("to_regprocedure('security_audit_issue_ids(jsonb, text, integer)') IS NOT NULL"),
        "trigger": await _exists(
            "EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'trg_security_audit_issue_ids'"
            " AND tgrelid = 'security_audit_logs'::regclass)"
        ),
        "missing index": await _exists("to_regclass('ix_security_audit_issue_ids_missing') IS NOT NULL"),
        "credential index": await _exists("to_regclass('ix_credential_audit_logs_created_at') IS NOT NULL"),
    }


async def _job_done() -> bool:
    return await _exists("EXISTS (SELECT 1 FROM maintenance_jobs WHERE job = 'audit_issue_ids' AND state = 'done')")


async def _set_aside_other_rows() -> None:
    """Move every audit row the test did not write into :data:`_STASH`, so the table holds only the test's.

    The migration marks the backfill done only when no row lacks the column, and the plan check
    reads the default partition: rows other tests left (the serial run follows the parallel one on
    the same database, and a row written outside a test's tracking stays) would decide both. A
    stash a killed run left behind is put back first, never dropped. The move is one statement,
    so a row is always in exactly one of the two tables.
    """
    await _put_back_other_rows()
    await _execute(f"CREATE TABLE {_STASH} (LIKE security_audit_logs)")
    await _execute(
        f"WITH moved AS (DELETE FROM security_audit_logs RETURNING *) INSERT INTO {_STASH} SELECT * FROM moved"
    )


async def _put_back_other_rows() -> None:
    """Put the rows :func:`_set_aside_other_rows` moved back, ids included (at head); nothing without a stash.

    The audit table's trigger recomputes ``issue_ids`` of each row put back from its details, so a
    stored value is replaced by the one the trigger gives now. The move back is one statement too.
    """
    if not await _exists(f"to_regclass('{_STASH}') IS NOT NULL"):
        return
    columns = ", ".join(
        f'"{name}"'
        for (name,) in await _execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = :t ORDER BY ordinal_position",
            {"t": _STASH},
        )
    )
    await _execute(
        f"WITH back AS (DELETE FROM {_STASH} RETURNING {columns})"
        f" INSERT INTO security_audit_logs ({columns}) SELECT {columns} FROM back ON CONFLICT DO NOTHING"
    )
    await _execute(f"DROP TABLE {_STASH}")


async def test_the_upgrade_adds_the_column_trigger_and_indexes_and_the_downgrade_takes_them_away() -> None:
    try:
        await _set_aside_other_rows()
        _alembic("downgrade", "0154")
        assert set((await _schema()).values()) == {False}
        await _insert("before")

        _alembic("upgrade", "0155")
        assert set((await _schema()).values()) == {True}
        assert await _column_of("before") == [(None,)]  # left to the backfill
        assert not await _job_done()
        await _insert("after")
        assert await _column_of("after") == [([1700000001],)]
        valid, partitions, covered = await _missing_state()
        assert valid is True and partitions > 0 and covered == partitions
        # The migration's check and the backfill's probe read the partial index, not the table: on a
        # partition of 5,000 filled rows (1985, the default partition) with real statistics.
        await _execute(
            "INSERT INTO security_audit_logs (event_type, details, created_at)"
            " SELECT 'resource_access', jsonb_build_object('marker', CAST(:m AS text)),"
            " timestamptz '1985-01-01 00:00+00' + g * interval '1 minute' FROM generate_series(1, 5000) AS g",
            {"m": _MARKER},
        )
        await _execute("ANALYZE security_audit_logs_default")
        for sql in (
            "SELECT EXISTS (SELECT 1 FROM security_audit_logs_default WHERE issue_ids IS NULL)",
            "SELECT id FROM security_audit_logs_default WHERE id < 9223372036854775807 AND issue_ids IS NULL"
            " ORDER BY id DESC LIMIT 1000",
        ):
            plan = "\n".join(str(row[0]) for row in await _execute(f"EXPLAIN {sql}"))
            assert "issue_ids_missing" in plan and "Seq Scan" not in plan, plan

        # An upgrade with no row lacking the column marks the backfill done.
        _alembic("downgrade", "0154")
        assert set((await _schema()).values()) == {False}
        await _execute("DELETE FROM security_audit_logs WHERE details->>'marker' = :m", {"m": _MARKER})
        _alembic("upgrade", "0155")
        assert await _job_done()  # nothing to fill: marked done
        valid, partitions, covered = await _missing_state()
        assert valid is True and covered == partitions
    finally:
        try:
            _alembic("upgrade", "head")
            await _execute("DELETE FROM security_audit_logs WHERE details->>'marker' = :m", {"m": _MARKER})
        finally:
            await _put_back_other_rows()
