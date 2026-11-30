"""The daily notification retention task: scheduled, locked, and configured by ``NOTIFICATION_RETENTION_DAYS``."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from specivo.core.config import get_settings

pytestmark = pytest.mark.unit


def test_the_task_runs_daily() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["purge-old-notifications"]
    assert entry["task"] == "specivo.tasks.cleanup.purge_old_notifications"
    assert entry["schedule"] == 86400


def test_retention_defaults_to_90_days() -> None:
    assert type(get_settings()).model_fields["notification_retention_days"].default == 90


@asynccontextmanager
async def _lock(acquired: bool):
    yield acquired


async def _run(*, acquired: bool, retention_days: int) -> tuple[int, AsyncMock]:
    from specivo.tasks.cleanup import _purge_old_notifications_async

    session = MagicMock()

    @asynccontextmanager
    async def fake_session():
        yield session

    purge = AsyncMock(return_value=7)
    with (
        patch("specivo.tasks.cleanup.beat_lock", lambda *_a, **_k: _lock(acquired)),
        patch("specivo.tasks._async.task_session", fake_session),
        patch("specivo.services.notification_store.purge_old_notifications", purge),
        patch.object(get_settings(), "notification_retention_days", retention_days),
    ):
        return await _purge_old_notifications_async(), purge


async def test_the_task_purges_with_the_configured_retention_under_the_lock() -> None:
    count, purge = await _run(acquired=True, retention_days=30)
    assert count == 7
    assert purge.await_args.args[1] == 30


async def test_the_task_skips_when_another_worker_holds_the_lock() -> None:
    count, purge = await _run(acquired=False, retention_days=30)
    assert count == 0
    purge.assert_not_awaited()


async def test_zero_retention_keeps_everything() -> None:
    count, purge = await _run(acquired=True, retention_days=0)
    assert count == 0
    purge.assert_not_awaited()
