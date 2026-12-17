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


#: Seconds a coroutine has, after the soft time limit, to stop at a clean point of its own before it is cancelled.
SOFT_LIMIT_CANCEL_GRACE_SECONDS = 5.0


def run_async(coro):
    """Run an async coroutine in a new event loop (for Celery sync tasks).

    Past the task's soft time limit (Celery's ``SIGUSR1`` in a prefork worker)
    the exception is not raised wherever the loop happens to be, which would
    leave the coroutine suspended with its sessions and locks open. Instead
    :func:`specivo.core.task_limits.soft_limit_reached` turns true, so a long
    loop can stop between batches (the maintenance jobs do), and the coroutine
    is cancelled :data:`SOFT_LIMIT_CANCEL_GRACE_SECONDS` later if it is still
    running, so its ``finally`` blocks run. Either way the task then fails with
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
    thread of a process that has a Python handler for ``SIGUSR1`` (a prefork
    worker child); elsewhere the signal is left alone. The previous handler is
    put back afterwards.
    """
    from specivo.core.task_limits import mark_soft_limit_reached

    fired: list[bool] = []
    previous = signal.getsignal(signal.SIGUSR1) if hasattr(signal, "SIGUSR1") else None
    if not callable(previous) or threading.current_thread() is not threading.main_thread():
        yield fired
        return

    def cancel_later() -> None:
        logger.warning("Soft time limit reached; stopping the task")
        loop.call_later(SOFT_LIMIT_CANCEL_GRACE_SECONDS, task.cancel)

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
