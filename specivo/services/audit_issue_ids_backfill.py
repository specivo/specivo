"""Fill ``security_audit_logs.issue_ids`` of the rows written before migration 0155: a resumable job.

New rows get the column from the insert trigger (``specivo.services.audit_issue_refs``).
The rows already there are filled by this job, a maintenance job
(``maintenance_jobs``, job ``audit_issue_ids``, scope ``instance``) that
starts by itself: a worker queues it at start and the daily audit partition
task queues it again while it has not finished. Each run works for a slice
of time and queues the next one, until every partition is done.

Order: the monthly partitions newest first (the agent session pages read the
recent months most), then the default partition. Inside a partition, the rows
still without the column in descending id order, :data:`BATCH` at a time, each
batch committed with the job's cursor (``{"done": [partitions], "partition":
name, "before": id}``), so a stopped run loses at most one batch and the next
one resumes there. A partition dropped by retention meanwhile is simply not
in the list any more. Every partition is filled, the oldest included: until
the job has finished, the reads fall back to the regular expression for the
rows without the column; once it has, they read the column alone.
"""

from __future__ import annotations

import logging
import re
import time

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.task_limits import soft_limit_reached
from specivo.models.maintenance_job import JOB_DONE, MaintenanceJob
from specivo.services import maintenance_jobs as jobs
from specivo.services.audit_issue_refs import JOB_AUDIT_ISSUE_IDS, JOB_SCOPE, forget_derived

logger = logging.getLogger(__name__)

#: Rows per batch (one transaction).
BATCH = 1000
#: A run works this long, then leaves the rest to the next one.
SLICE_SECONDS = 120.0

PARENT = "security_audit_logs"
_MONTHLY = re.compile(rf"^{PARENT}_(\d{{4}})_(\d{{2}})$")
#: Above every id: the cursor of a partition not started yet.
_TOP = 2**63 - 1

#: Outcomes of :func:`run_slice`.
CURRENT = "current"  # nothing to do: the job finished before
FINISHED = "finished"
CONTINUE = "continue"


async def partitions(session: AsyncSession) -> list[str]:
    """The partitions to fill, in order: monthly ones newest first, then the others (the default one)."""
    rows = await session.execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
            " WHERE i.inhparent = to_regclass(:parent) AND NOT i.inhdetachpending"
        ),
        {"parent": PARENT},
    )
    names = [str(name) for (name,) in rows]
    monthly = sorted((n for n in names if _MONTHLY.match(n)), reverse=True)
    return monthly + sorted(n for n in names if not _MONTHLY.match(n))


async def is_finished(session: AsyncSession) -> bool:
    """Whether the job finished: every row written before the column has it."""
    state = await session.scalar(
        select(MaintenanceJob.state).where(MaintenanceJob.job == JOB_AUDIT_ISSUE_IDS, MaintenanceJob.scope == JOB_SCOPE)
    )
    return state == JOB_DONE


async def run_slice(
    session: AsyncSession,
    *,
    slice_seconds: float = SLICE_SECONDS,
    batch_size: int = BATCH,
    task_id: str | None = None,
) -> str:
    """One run: fill batches until done (:data:`FINISHED`) or out of time (:data:`CONTINUE`).

    :data:`CURRENT` when the job finished before. The caller holds the job's
    run lock. A failure is recorded on the job (its cursor kept) and raised.
    """
    if await is_finished(session):
        return CURRENT
    deadline = time.monotonic() + slice_seconds
    run = await jobs.start(session, JOB_AUDIT_ISSUE_IDS, JOB_SCOPE, task_id=task_id, total=lambda: _total(session))
    await session.commit()
    try:
        outcome = await _fill(session, run, deadline, batch_size)
        if outcome == FINISHED:
            await jobs.finish(session, run)
            await session.commit()
            forget_derived()
            logger.info("Audit issue ids: every row filled (%d this pass)", run.processed)
    except jobs.STOPPED as exc:
        await jobs.record_failure(session, run, exc)
        raise
    return outcome


async def _total(session: AsyncSession) -> tuple[int | None, bool]:
    """Rows of the audit table by the planner's statistics (an estimate: counting would read it all)."""
    rows = await session.scalar(
        text(
            "SELECT coalesce(sum(greatest(c.reltuples, 0)), 0)::bigint FROM pg_inherits i"
            " JOIN pg_class c ON c.oid = i.inhrelid WHERE i.inhparent = to_regclass(:parent)"
        ),
        {"parent": PARENT},
    )
    return int(rows or 0), True


def _fill_sql(partition: str) -> str:
    """Fill one batch of *partition*: its newest rows without the column below ``:before``."""
    table = '"' + partition.replace('"', '""') + '"'
    return (
        f"UPDATE {table} SET issue_ids = security_audit_issue_ids(details, resource_type, resource_id)"  # noqa: S608
        f" WHERE id = ANY(ARRAY(SELECT id FROM {table} WHERE id < :before AND issue_ids IS NULL"
        " ORDER BY id DESC LIMIT :batch)) AND issue_ids IS NULL RETURNING id"
    )


async def _fill(session: AsyncSession, run: jobs.JobRun, deadline: float, batch_size: int) -> str:
    done = list(run.cursor.get("done", []))
    for partition in await partitions(session):
        if partition in done:
            continue
        before = int(run.cursor.get("before") or _TOP) if run.cursor.get("partition") == partition else _TOP
        while True:
            if time.monotonic() >= deadline or soft_limit_reached():
                return CONTINUE
            filled = list(
                (await session.execute(text(_fill_sql(partition)), {"before": before, "batch": batch_size})).scalars()
            )
            if len(filled) < batch_size:
                done.append(partition)
                await jobs.advance(session, run, {"done": done}, len(filled))
                await session.commit()
                break
            before = min(int(i) for i in filled)
            await jobs.advance(session, run, {"done": done, "partition": partition, "before": before}, len(filled))
            await session.commit()
    return FINISHED


__all__ = ["BATCH", "CONTINUE", "CURRENT", "FINISHED", "is_finished", "partitions", "run_slice"]
