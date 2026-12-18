"""The ``audit_issue_ids`` maintenance job: rows written before the column get it, newest first, resumably.

Rows are made "older than the column" by setting ``issue_ids`` back to NULL;
the job fills them with the trigger's own function, records its cursor after
every batch, resumes from it after a stop, and marks itself done, which turns
the reads over to the column alone. The chain's queueing is checked without a
broker.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.maintenance_job import JOB_DONE, MaintenanceJob
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_issue_ids_backfill as backfill
from specivo.services import audit_issue_refs
from specivo.tasks import audit_issue_ids as task

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _job(db: AsyncSession) -> MaintenanceJob | None:
    return await db.scalar(
        select(MaintenanceJob)
        .where(MaintenanceJob.job == audit_issue_refs.JOB_AUDIT_ISSUE_IDS)
        .execution_options(populate_existing=True)
    )


async def _seed(db: AsyncSession, count: int) -> tuple[list[int], list[int]]:
    """*count* rows naming the issue ids 1..count (numbers need no issue to be stored), made old."""
    ids = []
    for n in range(count):
        log = SecurityAuditLog(
            event_type="resource_access",
            details={"tool": "probe", "issue_id": 1_500_000_000 + n},
            created_at=datetime(2026, 12, 1 + n % 10, tzinfo=UTC),
        )
        db.add(log)
        await db.flush()
        ids.append(int(log.id))
    await db.execute(update(SecurityAuditLog).where(SecurityAuditLog.id.in_(ids)).values(issue_ids=None))
    await db.execute(delete(MaintenanceJob).where(MaintenanceJob.job == audit_issue_refs.JOB_AUDIT_ISSUE_IDS))
    await db.commit()
    return ids, [1_500_000_000 + n for n in range(count)]


async def _filled(db: AsyncSession, ids: list[int]) -> dict[int, Any]:
    rows = await db.execute(select(SecurityAuditLog.id, SecurityAuditLog.issue_ids).where(SecurityAuditLog.id.in_(ids)))
    return dict(rows.all())


async def test_the_job_fills_every_row_resumes_after_a_stop_and_finishes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, numbers = await _seed(db_session, 7)
    assert not await backfill.is_finished(db_session)

    # A run stopped after two batches of the rows' partition (its soft time limit): the cursor says where.
    # Every newer partition (empty here) takes one check of the limit first.
    home = await db_session.scalar(
        select(text("tableoid::regclass::text")).select_from(SecurityAuditLog).where(SecurityAuditLog.id == ids[0])
    )
    checks = iter([False] * ((await backfill.partitions(db_session)).index(home) + 2))
    monkeypatch.setattr(backfill, "soft_limit_reached", lambda: next(checks, True))
    assert await backfill.run_slice(db_session, batch_size=2) == backfill.CONTINUE
    job = await _job(db_session)
    assert job is not None and job.state == "running" and job.processed == 4
    assert set(job.cursor) == {"done", "partition", "before", "walk", "walk_filled"}
    filled = await _filled(db_session, ids)
    # Newest first: the four highest ids are filled.
    assert [i for i in sorted(ids, reverse=True) if filled[i] is not None] == sorted(ids, reverse=True)[:4]

    # The next run resumes there and finishes.
    monkeypatch.setattr(backfill, "soft_limit_reached", lambda: False)
    assert await backfill.run_slice(db_session, batch_size=2) == backfill.FINISHED
    job = await _job(db_session)
    assert job is not None and job.state == JOB_DONE and job.processed == 7
    assert await _filled(db_session, ids) == {i: [n] for i, n in zip(ids, numbers, strict=True)}
    assert await backfill.is_finished(db_session)

    # Done stays done: a later run does nothing.
    assert await backfill.run_slice(db_session) == backfill.CURRENT


async def test_a_row_left_without_the_column_behind_the_walk_keeps_the_job_from_finishing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row that loses the column in a partition already walked (a gap) is found by the next walk."""
    ids, numbers = await _seed(db_session, 3)
    real_advance = backfill.jobs.advance
    gaps: list[int] = []

    async def advance(session: AsyncSession, run: Any, cursor: dict[str, Any], processed: int) -> None:
        await real_advance(session, run, cursor, processed)
        if cursor.get("walk") == 0 and len(cursor["done"]) == len(await backfill.partitions(session)) and not gaps:
            # The first walk has just passed every partition: a row written in the gap, without the column.
            await session.execute(update(SecurityAuditLog).where(SecurityAuditLog.id == ids[0]).values(issue_ids=None))
            gaps.append(ids[0])

    monkeypatch.setattr(backfill.jobs, "advance", advance)
    assert await backfill.run_slice(db_session, batch_size=2) == backfill.FINISHED
    assert gaps == [ids[0]]
    job = await _job(db_session)
    assert job is not None and job.state == JOB_DONE and job.cursor["walk"] == 2  # walk 1 refilled it, 2 found none
    assert await _filled(db_session, ids) == {i: [n] for i, n in zip(ids, numbers, strict=True)}


async def test_rows_that_keep_appearing_without_the_column_stop_after_the_walk_cap(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Something writing rows without the column after every walk: the job finishes after MAX_WALKS, saying so."""
    ids, _numbers = await _seed(db_session, 2)
    real_advance = backfill.jobs.advance

    async def advance(session: AsyncSession, run: Any, cursor: dict[str, Any], processed: int) -> None:
        await real_advance(session, run, cursor, processed)
        if len(cursor["done"]) == len(await backfill.partitions(session)):
            await session.execute(update(SecurityAuditLog).where(SecurityAuditLog.id == ids[0]).values(issue_ids=None))

    monkeypatch.setattr(backfill.jobs, "advance", advance)
    with caplog.at_level("WARNING", logger=backfill.__name__):
        assert await backfill.run_slice(db_session, batch_size=2) == backfill.FINISHED
    job = await _job(db_session)
    assert job is not None and job.state == JOB_DONE and job.cursor["walk"] == backfill.MAX_WALKS - 1
    assert "1 row(s) still without issue_ids" in caplog.text


async def test_the_partitions_come_newest_month_first_and_the_default_last(db_session: AsyncSession) -> None:
    names = await backfill.partitions(db_session)
    monthly = [n for n in names if n != "security_audit_logs_default"]
    assert monthly == sorted(monthly, reverse=True)
    assert names[-1] == "security_audit_logs_default"


async def test_the_job_fills_with_the_trigger_rule(db_session: AsyncSession) -> None:
    """The function the job runs is the one the trigger runs: same column for the same row."""
    ids, _numbers = await _seed(db_session, 1)
    await db_session.execute(
        text("INSERT INTO security_audit_logs (event_type, details) VALUES ('resource_access', :d)"),
        {"d": '{"tool": "probe", "marker": "twin", "issue_id": 1500000000}'},
    )
    twin = await db_session.scalar(
        select(SecurityAuditLog.issue_ids).where(SecurityAuditLog.details["marker"].astext == "twin")
    )
    assert await backfill.run_slice(db_session) == backfill.FINISHED
    assert (await _filled(db_session, ids))[ids[0]] == twin == [1_500_000_000]


async def test_the_chain_queues_its_next_slice_only_while_there_is_work(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(task.backfill_audit_issue_ids, "apply_async", lambda **kw: sent.append(kw))
    assert task.queue_next_slice("continue", 0)
    assert task.queue_next_slice("error", 1)
    for outcome in ("finished", "current", "busy"):
        assert not task.queue_next_slice(outcome, 0)
    assert not task.queue_next_slice("error", task.MAX_ERRORS - 1)
    assert [kw.get("countdown") for kw in sent] == [task.NEXT_SLICE_SECONDS, 2 * task.ERROR_RETRY_SECONDS]
