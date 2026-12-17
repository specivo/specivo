"""Shared async primitives for Celery sync tasks.

Celery's prefork worker reuses one child process for many tasks, and each task
runs its coroutine in a *new* event loop via :func:`run_async`. A shared cached
engine (the module-level pool in :mod:`specivo.core.database`) keeps its asyncpg
connections bound to the loop they were first opened on, so a later task running
in a different loop fails with ``RuntimeError: Event loop is closed`` or
"got Future attached to a different loop". :func:`task_session` sidesteps this by
creating and disposing a dedicated ``NullPool`` engine inside each task, so no
pooled connection is ever reused across loops.

This module must not import any ``specivo.tasks.*`` module to avoid a circular
import with ``specivo/tasks/__init__.py``.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import NoReturn

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from specivo.core.config import get_settings

logger = logging.getLogger(__name__)


#: Shortest time, in seconds, a coroutine has after the soft time limit to stop at a clean
#: point of its own (between two batches) before it is cancelled.
SOFT_LIMIT_CANCEL_GRACE_SECONDS = 30.0


def cancel_grace(soft: float | None, hard: float | None) -> float:
    """Seconds between the soft time limit and the cancel: half the gap to the hard limit, at least the minimum.

    A batch of a maintenance job may take a while (a page of embeddings on a
    slow CPU); it should end on its own, and if it does not, the cancel still
    leaves the rest of the gap for the coroutine to record its failure.
    Never more than three quarters of the gap.
    """
    if not soft or not hard or hard <= soft:
        return SOFT_LIMIT_CANCEL_GRACE_SECONDS
    gap = hard - soft
    return min(max(SOFT_LIMIT_CANCEL_GRACE_SECONDS, gap // 2), gap * 0.75)


def _current_limits() -> tuple[float | None, float | None]:
    """``(soft, hard)`` of the Celery task running now: its call's limits, else the task's own."""
    from celery import current_task

    task = current_task._get_current_object()  # a proxy: None outside a task
    if task is None:
        return None, None
    hard, soft = getattr(task.request, "timelimit", None) or (None, None)
    return soft or task.soft_time_limit, hard or task.time_limit


def run_async(coro):
    """Run an async coroutine in a new event loop (for Celery sync tasks).

    Past the task's soft time limit (Celery's ``SIGUSR1`` in a prefork worker)
    the exception is not raised wherever the loop happens to be, which would
    leave the coroutine suspended with its sessions and locks open. Instead
    :func:`specivo.core.task_limits.soft_limit_reached` turns true, so a long
    loop can stop between batches (the maintenance jobs do), and the coroutine
    is cancelled :func:`cancel_grace` seconds later if it is still running, so
    its ``except`` and ``finally`` blocks run (a maintenance job records its
    failure there, so the retry resumes). Either way the task then fails with
    ``SoftTimeLimitExceeded``, as Celery expects.
    """
    from specivo.core.task_limits import reset_soft_limit

    reset_soft_limit()
    loop = asyncio.new_event_loop()
    task = loop.create_task(coro)
    try:
        with _soft_limit_stops(loop, task) as fired:
            try:
                return loop.run_until_complete(task)
            except asyncio.CancelledError:
                if fired:
                    raise SoftTimeLimitExceeded() from None
                raise
    finally:
        loop.close()


@contextmanager
def _soft_limit_stops(loop: asyncio.AbstractEventLoop, task: asyncio.Task) -> Iterator[list[bool]]:
    """While the block runs, the soft time limit's signal stops *task* cleanly (see :func:`run_async`).

    Yields a list that holds ``True`` once the signal came. Only in the main
    thread of a prefork worker child, where ``SIGUSR1`` is billiard's soft
    time limit; elsewhere (a solo worker, where it is Celery's "cry" handler,
    the api, tests) the signal is left alone. The previous handler is put
    back afterwards.
    """
    from billiard.pool import soft_timeout_sighandler  # type: ignore[import-untyped]

    from specivo.core.task_limits import mark_soft_limit_reached

    fired: list[bool] = []
    previous = signal.getsignal(signal.SIGUSR1) if hasattr(signal, "SIGUSR1") else None
    if previous is not soft_timeout_sighandler or threading.current_thread() is not threading.main_thread():
        yield fired
        return
    grace = cancel_grace(*_current_limits())

    def cancel_later() -> None:
        logger.warning("Soft time limit reached; the task stops at its next batch or in %d seconds", grace)
        loop.call_later(grace, task.cancel)

    def on_soft_limit(_signum: int, _frame: object) -> None:
        # Runs between two bytecodes of the main thread, maybe inside the loop: only
        # set the flag and hand the rest to the loop.
        fired.append(True)
        mark_soft_limit_reached()
        loop.call_soon_threadsafe(cancel_later)

    # One swap in and one swap back: the signal is never left without a handler in between.
    signal.signal(signal.SIGUSR1, on_soft_limit)
    try:
        yield fired
    finally:
        signal.signal(signal.SIGUSR1, previous)


@asynccontextmanager
async def task_session():
    """Yield a session on a per-call engine bound to the current event loop.

    Celery's prefork worker reuses one child process for many tasks, each run
    by :func:`run_async` in a *new* loop. The shared cached engine's asyncpg
    connections stay bound to the first loop, so later tasks fail with
    "got Future attached to a different loop". A dedicated NullPool engine
    created and disposed inside the task avoids any cross-loop pool reuse.

    Live events the session committed are sent by tasks on this loop
    (``specivo.realtime.publisher``); they are awaited before the engine is
    disposed, because the loop ends right after the task's coroutine.
    """
    from specivo.realtime.publisher import drain

    # A task's errors reach logs, Celery results and stored job rows: keep the
    # statement parameters (row content) out of their messages.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            yield session
    finally:
        await drain()
        await engine.dispose()


def raise_named(exc: Exception) -> NoReturn:
    """Re-raise a failed run's error for Celery: by name only, its message can quote row content.

    ``LockLostError`` (our own message) goes through as itself.
    """
    from specivo.core.locks import LockLostError
    from specivo.services.search_index_service import describe_error

    if isinstance(exc, LockLostError):
        raise exc
    raise RuntimeError(describe_error(exc)) from None
