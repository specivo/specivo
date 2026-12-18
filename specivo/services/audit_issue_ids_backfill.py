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
name, "before": id, "walk": n, "walk_filled": rows}``), so a stopped run
loses at most one batch and the next one resumes there. A partition dropped
by retention meanwhile is simply not in the list any more.

**Done only when nothing is left.** After a walk the partitions are listed
again: one attached or created meanwhile is walked too. The job is marked
done only after a whole walk filled no row; a walk that filled rows is
followed by another from the top, which also finds rows written in a gap (by
a process that ran without the trigger, or below a cursor already passed).
Every probe for such rows reads the partial index of the rows without the
column (``ix_security_audit_issue_ids_missing``), so a confirming walk over
filled partitions costs an index lookup each, not a scan. At most
:data:`MAX_WALKS` walks: rows still appearing after that (something keeps
writing them without the trigger) are left, with a warning giving their
count, and the job is marked done anyway. The reads do not depend on the job:
they read a row without the column with the regular expression whatever its
state (``specivo.services.audit_issue_refs``).
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.task_limits import soft_limit_reached
from specivo.models.maintenance_job import JOB_DONE, MaintenanceJob
from specivo.services import maintenance_jobs as jobs
from specivo.services.audit_issue_refs import JOB_AUDIT_ISSUE_IDS, JOB_SCOPE

logger = logging.getLogger(__name__)

#: Rows per batch (one transaction).
BATCH = 1000
#: A run works this long, then leaves the rest to the next one.
SLICE_SECONDS = 120.0
#: Walks over the partitions before the job finishes even if rows keep appearing without the column.
MAX_WALKS = 3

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


@dataclass
class _Walk:
    """Where the job stands: the partitions done in this walk, its number and the rows it filled."""

    done: list[str]
    number: int
    filled: int

    def cursor(self, **more: object) -> dict[str, object]:
        return {"done": list(self.done), "walk": self.number, "walk_filled": self.filled, **more}


async def _fill(session: AsyncSession, run: jobs.JobRun, deadline: float, batch_size: int) -> str:
    cursor = dict(run.cursor)
    walk: _Walk | None = _Walk(
        list(cursor.get("done", [])), int(cursor.get("walk", 0)), int(cursor.get("walk_filled", 0))
    )
    while walk is not None:
        todo = [p for p in await partitions(session) if p not in walk.done]
        if not todo:
            walk = await _next_walk(session, run, walk)
            continue
        before = int(cursor.get("before") or _TOP) if cursor.get("partition") == todo[0] else _TOP
        if not await _fill_partition(session, run, walk, todo[0], before, deadline, batch_size):
            return CONTINUE
        cursor = {}
    return FINISHED


async def _next_walk(session: AsyncSession, run: jobs.JobRun, walk: _Walk) -> _Walk | None:
    """After a whole walk: the next one from the top when it filled rows, or None when the job is done."""
    if walk.filled == 0:
        return None
    if walk.number + 1 >= MAX_WALKS:
        left = await session.scalar(text(f"SELECT count(*) FROM {PARENT} WHERE issue_ids IS NULL"))  # noqa: S608
        logger.warning(
            "Audit issue ids: %d walks done and %d row(s) still without issue_ids; finishing anyway "
            "(they are read with the regular expression)",
            MAX_WALKS,
            int(left or 0),
        )
        return None
    walk = _Walk([], walk.number + 1, 0)
    await jobs.advance(session, run, walk.cursor(), 0)
    await session.commit()
    return walk


async def _fill_partition(
    session: AsyncSession, run: jobs.JobRun, walk: _Walk, partition: str, before: int, deadline: float, batch: int
) -> bool:
    """Fill *partition* below *before*, batch by batch; False when the time ran out first."""
    while True:
        if time.monotonic() >= deadline or soft_limit_reached():
            return False
        statement = text(_fill_sql(partition))
        filled = list((await session.execute(statement, {"before": before, "batch": batch})).scalars())
        walk.filled += len(filled)
        if len(filled) < batch:
            walk.done.append(partition)
            await jobs.advance(session, run, walk.cursor(), len(filled))
            await session.commit()
            return True
        before = min(int(i) for i in filled)
        await jobs.advance(session, run, walk.cursor(partition=partition, before=before), len(filled))
        await session.commit()


__all__ = ["BATCH", "CONTINUE", "CURRENT", "FINISHED", "is_finished", "partitions", "run_slice"]
