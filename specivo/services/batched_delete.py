"""Deleting rows in committed batches until done, within a time budget: the loop of the retention purges.

A purge statement deletes at most one batch (its ``LIMIT``). The loop runs it
and commits, again and again, until a batch comes back short (nothing left),
the time budget is spent, the batch cap is reached, or the Celery task passed
its soft time limit. Each batch holds its row locks only until its commit, so
writers are never blocked for long, and every run is bounded however large
the backlog: the next run goes on where this one stopped.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from specivo.core.task_limits import soft_limit_reached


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
) -> BatchedDelete:
    """Run *statement* (deleting at most *batch_size* rows) and commit, until done or out of budget.

    Stops after a short batch (done), or before the next batch once
    *time_budget* seconds have passed since *started* (a ``time.monotonic()``
    reading, such as when the caller took its lock; default now), *max_batches*
    batches ran, or the task is past its soft time limit.
    """
    deadline = (time.monotonic() if started is None else started) + time_budget
    deleted = batches = 0
    while True:
        result = await session.execute(statement)
        await session.commit()
        count = int(getattr(result, "rowcount", 0) or 0)
        deleted += count
        batches += 1
        if count < batch_size:
            return BatchedDelete(deleted, batches, stopped_early=False)
        if batches >= max_batches or time.monotonic() >= deadline or soft_limit_reached():
            return BatchedDelete(deleted, batches, stopped_early=True)
