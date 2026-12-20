"""The audit rows of the audit log's own retention, and the dashboard warning after repeated failures.

The retention results are built by hand: a real run drops every month before
its cutoff, which would meet the months other test modules make (the drop
itself and the failure's SQLSTATE are covered in ``test_audit_partitions``).
The failure streak is read from the newest failure or recovery row of the
whole table; ``db_session`` rolls back after each test, so no other test sees
the rows written here.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_retention
from specivo.tasks.partition_management import DroppedMonth, RetentionFailure, RetentionResult
from specivo.testing.conftest_base import only_own_audit_rows

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_CUTOFF = date(1991, 11, 1)
_BUSY = RetentionFailure("security_audit_logs_1990_09", "LockNotAvailableError", "55P03")


async def _own(db: AsyncSession, *events: str) -> list[SecurityAuditLog]:
    rows = await db.scalars(
        only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.event_type.in_(events))).order_by(
            SecurityAuditLog.id
        )
    )
    return list(rows)


async def _run(db: AsyncSession, result: RetentionResult, today: date | None = None) -> None:
    await audit_retention.record(db, result, 12, today=today)
    await db.commit()


async def test_each_month_dropped_and_the_old_default_rows_get_a_row(db_session: AsyncSession) -> None:
    result = RetentionResult(
        cutoff=_CUTOFF,
        dropped=[
            DroppedMonth("security_audit_logs_1990_09", "FOR VALUES FROM ('1990-09-01') TO ('1990-10-01')", 42),
            DroppedMonth("security_audit_logs_1990_10", None, None),
        ],
        default_deleted=7,
    )
    await _run(db_session, result)

    dropped = await _own(db_session, "audit_partition_dropped")
    assert [row.details for row in dropped] == [
        {
            "partition": "security_audit_logs_1990_09",
            "bounds": "FOR VALUES FROM ('1990-09-01') TO ('1990-10-01')",
            "rows_estimate": 42,
            "retention_months": 12,
            "cutoff": "1991-11-01",
        },
        {
            "partition": "security_audit_logs_1990_10",
            "bounds": None,
            "rows_estimate": None,
            "retention_months": 12,
            "cutoff": "1991-11-01",
        },
    ]
    assert all(row.user_id is None and row.ip_address is None for row in dropped)
    pruned = await _own(db_session, "audit_rows_pruned")
    assert [row.details for row in pruned] == [
        {"partition": "security_audit_logs_default", "rows": 7, "cutoff": "1991-11-01"}
    ]


async def test_a_run_that_did_nothing_or_was_skipped_writes_nothing(db_session: AsyncSession) -> None:
    await _run(db_session, RetentionResult(cutoff=_CUTOFF))
    await _run(db_session, RetentionResult(skipped=True, cutoff=_CUTOFF, failures=[_BUSY]))

    assert await _own(db_session, *audit_retention._STREAK_EVENTS, "audit_partition_dropped") == []


async def test_failed_days_count_up_warn_the_admin_and_end_with_a_recovery(
    db_session: AsyncSession, admin_client: AsyncClient
) -> None:
    failing = RetentionResult(cutoff=_CUTOFF, failures=[_BUSY])
    today = date.today()
    # Two failed runs on one day (a worker start and its retry) count once.
    await _run(db_session, failing, today)
    await _run(db_session, failing, today)
    assert await audit_retention.failure_streak(db_session) == 1
    for day in range(1, audit_retention.WARN_AFTER - 1):
        await _run(db_session, failing, today + timedelta(days=day))
    assert await audit_retention.failure_streak(db_session) == audit_retention.WARN_AFTER - 1
    page = await admin_client.get("/admin/")
    assert page.status_code == 200
    assert 'data-testid="admin-audit-retention-failing"' not in page.text

    await _run(db_session, failing, today + timedelta(days=audit_retention.WARN_AFTER))
    page = await admin_client.get("/admin/")
    assert 'data-testid="admin-audit-retention-failing"' in page.text
    assert f"{audit_retention.WARN_AFTER} days in a row" in page.text

    failed = await _own(db_session, "audit_retention_failed")
    assert [row.details["failed_days"] for row in failed] == [1, 1, *range(2, audit_retention.WARN_AFTER + 1)]
    assert failed[-1].details["failures"] == [
        {"target": "security_audit_logs_1990_09", "error": "LockNotAvailableError", "sqlstate": "55P03"}
    ]

    # Retention turned off ends the streak too.
    await _run(db_session, RetentionResult())
    recovered = await _own(db_session, "audit_retention_recovered")
    assert [row.details for row in recovered] == [{"failed_days": audit_retention.WARN_AFTER}]
    assert await audit_retention.failure_streak(db_session) == 0
    page = await admin_client.get("/admin/")
    assert 'data-testid="admin-audit-retention-failing"' not in page.text


async def test_a_run_that_crashes_is_recorded_and_raised(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.tasks import partition_management as pm

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise ConnectionResetError("the server went away")

    monkeypatch.setattr(pm, "ensure_partitions", broken)

    with pytest.raises(ConnectionResetError):
        await audit_retention.run(db_session, 12)

    [failed] = await _own(db_session, "audit_retention_failed")
    assert failed.details["failures"] == [{"target": "run", "error": "ConnectionResetError", "sqlstate": None}]
    assert failed.details["failed_days"] == 1
    assert "went away" not in str(failed.details)
