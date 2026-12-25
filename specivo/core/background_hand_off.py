"""Run a hand-off (queueing a Celery task) on a worker thread, so publishing never blocks the event loop.

An :class:`~specivo.core.after_commit.AfterCommitQueue` dispatch runs inside
SQLAlchemy's ``after_commit`` event, on the request's event loop. Publishing
to the broker there would block the loop while Redis answers (or times out),
so the dispatch hands the publish to a small thread pool and returns at once.
The hand-off itself must not raise: a sweeper picks up whatever it could not
queue. Tests call :meth:`BackgroundHandOff.wait` before they read the task
mock.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

#: Seconds :meth:`BackgroundHandOff.wait` waits by default.
WAIT_SECONDS = 5.0


class BackgroundHandOff:
    """A thread pool for hand-offs, with a way to wait for the ones in flight."""

    def __init__(self, name: str, *, max_workers: int = 1) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=name)
        self._inflight: set[Future[Any]] = set()
        self._lock = threading.Lock()

    def submit(self, fn: Callable[..., Any], *args: Any) -> None:
        """Run ``fn(*args)`` on the pool."""
        with self._lock:
            future = self._executor.submit(fn, *args)
            self._inflight.add(future)
        future.add_done_callback(self._forget)

    def _forget(self, future: Future[Any]) -> None:
        with self._lock:
            self._inflight.discard(future)

    def wait(self, timeout: float = WAIT_SECONDS) -> None:
        """Wait for the hand-offs still running (tests, and a process about to stop)."""
        with self._lock:
            pending = list(self._inflight)
        if pending:
            wait(pending, timeout=timeout)
