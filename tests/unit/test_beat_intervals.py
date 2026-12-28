"""The beat intervals written as literals in ``specivo.tasks`` are the constants they mirror."""

from __future__ import annotations

from importlib import import_module

import pytest

from specivo import tasks

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("literal", "module", "constant"),
    [
        ("_REPOSITORY_SWEEP_INTERVAL_SECONDS", "specivo.core.constants", "REPOSITORY_SWEEP_INTERVAL_SECONDS"),
        ("_WEBHOOK_SWEEP_INTERVAL_SECONDS", "specivo.core.constants", "WEBHOOK_SWEEP_INTERVAL_SECONDS"),
        ("_AGENT_SESSIONS_REFRESH_INTERVAL_SECONDS", "specivo.tasks.agent_sessions", "REFRESH_INTERVAL_SECONDS"),
        ("_SPEECH_POLL_INTERVAL_SECONDS", "specivo.tasks.speech", "POLL_INTERVAL_SECONDS"),
        ("_SPEECH_SWEEP_INTERVAL_SECONDS", "specivo.tasks.speech", "SWEEP_INTERVAL_SECONDS"),
    ],
)
def test_a_literal_is_the_constant_it_mirrors(literal: str, module: str, constant: str) -> None:
    assert getattr(tasks, literal) == getattr(import_module(module), constant)


def test_waiting_repository_deliveries_are_swept_before_the_first_retry_is_late() -> None:
    from specivo.core.constants import REPOSITORY_RETRY_BACKOFF_SECONDS

    entry = tasks.celery_app.conf.beat_schedule["sweep-repository-deliveries"]
    assert entry["task"] == "specivo.tasks.repositories.sweep_repository_deliveries"
    assert entry["schedule"] <= REPOSITORY_RETRY_BACKOFF_SECONDS[0]
