"""Every Celery task has a soft and a hard time limit, and the soft limit stops an async task cleanly."""

from __future__ import annotations

import asyncio
import os
import signal

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from specivo.core import task_limits
from specivo.core.task_limits import (
    TASK_FAMILIES,
    FamilyTimeLimits,
    TaskFamily,
    TaskTimeLimitSettings,
    family_limits,
    hard_limit_grace,
)

pytestmark = pytest.mark.unit


def _registered() -> dict:
    from specivo.tasks import celery_app

    return {name: task for name, task in celery_app.tasks.items() if not name.startswith("celery.")}


def test_every_registered_task_has_both_limits() -> None:
    missing = [
        name
        for name, task in _registered().items()
        if task.soft_time_limit is None or task.time_limit is None or task.soft_time_limit >= task.time_limit
    ]
    assert missing == []


def test_every_task_without_its_own_limits_has_a_family() -> None:
    """A new task must be put in a family (or set its limits); a renamed one must not leave a stale entry."""
    registered = _registered()
    assert sorted(name for name in task_limits.unclassified_tasks if name.startswith("specivo.")) == []
    assert sorted(set(TASK_FAMILIES) - set(registered)) == []


def test_family_tasks_carry_their_family_limits() -> None:
    registered = _registered()
    for name, family in TASK_FAMILIES.items():
        assert (registered[name].soft_time_limit, registered[name].time_limit) == family_limits(family), name


def test_a_decorator_limit_is_kept() -> None:
    from specivo.tasks.valkey_memory import check_valkey_memory

    assert (check_valkey_memory.soft_time_limit, check_valkey_memory.time_limit) == (30, 40)

    class Own:
        name = "specivo.tasks.cleanup.cleanup_expired_tokens"
        soft_time_limit = 5
        time_limit = 9

    assert FamilyTimeLimits().annotate(Own()) is None


def test_an_unknown_task_gets_the_default_family() -> None:
    class Plugin:
        name = "some_plugin.tasks.do_work"
        soft_time_limit = None
        time_limit = None

    soft, hard = family_limits(TaskFamily.DEFAULT)
    assert FamilyTimeLimits().annotate(Plugin()) == {"soft_time_limit": soft, "time_limit": hard}


def test_limits_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CELERY_SOFT_TIME_LIMIT_MAINTENANCE", "7200")
    settings = TaskTimeLimitSettings(_env_file=None)
    assert family_limits(TaskFamily.MAINTENANCE, settings) == (7200, 7200 + 720)
    assert family_limits(TaskFamily.EMAIL, settings) == (300, 330)
    assert hard_limit_grace(60) == 30


def test_a_too_small_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    monkeypatch.setenv("CELERY_SOFT_TIME_LIMIT_EMAIL", "1")
    with pytest.raises(ValidationError):
        TaskTimeLimitSettings(_env_file=None)


# ---------------------------------------------------------------------------
# The soft limit inside run_async
# ---------------------------------------------------------------------------


@pytest.fixture
def worker_like_signal():
    """A Python-level SIGUSR1 handler, as a prefork worker child has (billiard's raises SoftTimeLimitExceeded)."""

    def billiard_like(_signum, _frame):
        raise SoftTimeLimitExceeded()

    previous = signal.signal(signal.SIGUSR1, billiard_like)
    try:
        yield billiard_like
    finally:
        signal.signal(signal.SIGUSR1, previous)
        task_limits.reset_soft_limit()


def test_a_cooperative_coroutine_stops_at_its_next_batch(worker_like_signal) -> None:
    from specivo.tasks._async import run_async

    done: list[int] = []
    cleaned: list[bool] = []

    async def job() -> None:
        try:
            for batch in range(1000):
                task_limits.raise_if_soft_limit_reached()
                done.append(batch)
                if batch == 3:
                    os.kill(os.getpid(), signal.SIGUSR1)
                await asyncio.sleep(0.01)
        finally:
            cleaned.append(True)

    with pytest.raises(SoftTimeLimitExceeded):
        run_async(job())
    assert done == [0, 1, 2, 3]
    assert cleaned == [True]
    # The worker's own handler is back for whatever runs next.
    assert signal.getsignal(signal.SIGUSR1) is worker_like_signal


def test_a_coroutine_that_does_not_check_is_cancelled_after_the_grace(
    worker_like_signal, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.tasks import _async

    monkeypatch.setattr(_async, "SOFT_LIMIT_CANCEL_GRACE_SECONDS", 0.05)
    cleaned: list[bool] = []

    async def stubborn() -> None:
        os.kill(os.getpid(), signal.SIGUSR1)
        try:
            await asyncio.sleep(30)
        finally:
            cleaned.append(True)

    with pytest.raises(SoftTimeLimitExceeded):
        _async.run_async(stubborn())
    assert cleaned == [True]
    assert signal.getsignal(signal.SIGUSR1) is worker_like_signal


def test_the_next_task_starts_without_the_flag(worker_like_signal) -> None:
    from specivo.tasks._async import run_async

    task_limits.mark_soft_limit_reached()

    async def quick() -> bool:
        return task_limits.soft_limit_reached()

    assert run_async(quick()) is False


def test_outside_a_worker_the_signal_is_left_alone() -> None:
    from specivo.tasks._async import run_async

    before = signal.getsignal(signal.SIGUSR1)

    async def seen() -> object:
        return signal.getsignal(signal.SIGUSR1)

    assert run_async(seen()) is before


async def test_maintenance_jobs_stop_before_the_next_batch() -> None:
    from specivo.services import maintenance_jobs as jobs

    run = jobs.JobRun("fts_reindex", "instance")
    task_limits.mark_soft_limit_reached()
    try:
        # Raised before the session is touched: the batch in flight rolls back with the caller's transaction.
        with pytest.raises(SoftTimeLimitExceeded):
            await jobs.advance(None, run, {"last_id": 5}, 1)  # type: ignore[arg-type]
        with pytest.raises(SoftTimeLimitExceeded):
            await jobs.heartbeat(None, run)  # type: ignore[arg-type]
    finally:
        task_limits.reset_soft_limit()
    assert run.cursor == {}
