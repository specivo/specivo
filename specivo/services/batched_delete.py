"""Deleting rows in committed batches until done, within a time budget: the loop of the retention purges.

A purge statement deletes at most one batch (its ``LIMIT``). The loop runs it
and commits, again and again, until a batch comes back short (nothing left),
the time budget is spent, the batch cap is reached, or the Celery task passed
its soft time limit. Each batch holds its row locks only until its commit, so
writers are never blocked for long, and every run is bounded however large
the backlog: the next run goes on where this one stopped.

:func:`delete_and_record` adds the purge's audit row: written for every run
that deleted rows, also when a later batch fails, so rows already committed
as deleted are never gone without a trace.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from specivo.core.task_limits import soft_limit_reached

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BatchedDelete:
    """What one run of :func:`delete_in_batches` did."""

    deleted: int
    batches: int
    #: True when the run stopped with rows possibly left (budget, cap or soft limit).
    stopped_early: bool


async def delete_in_batches(
    session: AsyncSession,
    statement: Executable,
    *,
    batch_size: int,
    time_budget: float,
    max_batches: int,
    started: float | None = None,
    progress: list[BatchedDelete] | None = None,
) -> BatchedDelete:
    """Run *statement* (deleting at most *batch_size* rows) and commit, until done or out of budget.

    Stops after a short batch (done), or before the next batch once
    *time_budget* seconds have passed since *started* (a ``time.monotonic()``
    reading, such as when the caller took its lock; default now), *max_batches*
    batches ran, or the task is past its soft time limit. *progress*, when
    given, holds what the committed batches did so far (one entry, replaced
    after each commit), for a caller that must know it when a batch fails.
    """
    deadline = (time.monotonic() if started is None else started) + time_budget
    deleted = batches = 0
    while True:
        result = await session.execute(statement)
        await session.commit()
        count = int(getattr(result, "rowcount", 0) or 0)
        deleted += count
        batches += 1
        if progress is not None:
            progress[:] = [BatchedDelete(deleted, batches, stopped_early=True)]
        if count < batch_size:
            return BatchedDelete(deleted, batches, stopped_early=False)
        if batches >= max_batches or time.monotonic() >= deadline or soft_limit_reached():
            return BatchedDelete(deleted, batches, stopped_early=True)


async def delete_and_record(
    session: AsyncSession,
    statement: Executable,
    record: Callable[[BatchedDelete], Awaitable[None]],
    *,
    batch_size: int,
    time_budget: float,
    max_batches: int,
) -> BatchedDelete:
    """:func:`delete_in_batches`, then ``await record(run)`` when the run deleted rows.

    When a batch fails after others were committed, the session is rolled
    back, *record* gets what was committed (``stopped_early`` set), and the
    error is raised again: deletes already made are always recorded. A
    failure of *record* itself then is logged, so the batch's error is the
    one raised.
    """
    progress: list[BatchedDelete] = []
    try:
        run = await delete_in_batches(
            session,
            statement,
            batch_size=batch_size,
            time_budget=time_budget,
            max_batches=max_batches,
            progress=progress,
        )
    except BaseException:
        if progress and progress[0].deleted:
            try:
                await session.rollback()
                await record(progress[0])
            except Exception:
                logger.warning("Could not record a purge that failed after deleting rows", exc_info=True)
        raise
    if run.deleted:
        await record(run)
    return run
