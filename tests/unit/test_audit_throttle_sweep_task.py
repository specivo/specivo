"""The audit throttle sweep task: scheduled by beat, and a thin wrapper around the service's sweep."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


def test_the_sweep_runs_every_two_minutes() -> None:
    from specivo.services.audit_throttle import SWEEP_INTERVAL_SECONDS
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["sweep-audit-throttle"]
    assert entry["task"] == "specivo.tasks.audit_throttle.sweep_audit_throttle"
    assert entry["schedule"] == SWEEP_INTERVAL_SECONDS == 120


def test_the_task_sweeps_in_a_session_of_its_own() -> None:
    from specivo.tasks.audit_throttle import sweep_audit_throttle

    session = MagicMock()

    @asynccontextmanager
    async def fake_session():
        yield session

    sweep = AsyncMock(return_value=4)
    with (
        patch("specivo.tasks.audit_throttle.task_session", fake_session),
        patch("specivo.services.audit_throttle_sweep.sweep", sweep),
    ):
        assert sweep_audit_throttle() == 4
    sweep.assert_awaited_once_with(session)


def test_the_sweep_budget_leaves_room_under_the_soft_time_limit() -> None:
    from specivo.services.audit_throttle_sweep import SWEEP_BUDGET_SECONDS
    from specivo.tasks.audit_throttle import SOFT_TIME_LIMIT_SECONDS

    assert SWEEP_BUDGET_SECONDS <= SOFT_TIME_LIMIT_SECONDS - 20
