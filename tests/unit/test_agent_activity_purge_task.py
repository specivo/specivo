"""The daily agent activity retention task: scheduled, locked, and configured by ``AGENT_ACTIVITY_RETENTION_DAYS``."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.schedules import crontab

from specivo.core.config import get_settings
from specivo.core.task_limits import TASK_FAMILIES, TaskFamily

pytestmark = pytest.mark.unit

TASK = "specivo.tasks.cleanup.purge_agent_work_activities"


def test_the_task_runs_daily_in_the_retention_family() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["purge-agent-work-activities"]
    assert entry["task"] == TASK
    assert isinstance(entry["schedule"], crontab)
    assert TASK_FAMILIES[TASK] is TaskFamily.RETENTION


@asynccontextmanager
async def _lock(acquired: bool):
    yield acquired


async def _run(*, acquired: bool, retention_days: int) -> tuple[int, AsyncMock]:
    from specivo.tasks.cleanup import _purge_agent_work_activities_async

    session = MagicMock()

    @asynccontextmanager
    async def fake_session():
        yield session

    purge = AsyncMock(return_value=7)
    with (
        patch("specivo.tasks.cleanup.beat_lock", lambda *_a, **_k: _lock(acquired)),
        patch("specivo.tasks._async.task_session", fake_session),
        patch("specivo.services.agent_activity_retention.purge_expired_activities", purge),
        patch.object(get_settings(), "agent_activity_retention_days", retention_days),
    ):
        return await _purge_agent_work_activities_async(), purge


async def test_the_task_purges_with_the_configured_retention_under_the_lock() -> None:
    count, purge = await _run(acquired=True, retention_days=30)
    assert count == 7
    assert purge.await_args is not None
    assert purge.await_args.args[1] == 30


async def test_the_task_skips_when_another_worker_holds_the_lock() -> None:
    count, purge = await _run(acquired=False, retention_days=30)
    assert count == 0
    purge.assert_not_awaited()


async def test_zero_retention_keeps_everything() -> None:
    count, purge = await _run(acquired=True, retention_days=0)
    assert count == 0
    purge.assert_not_awaited()
