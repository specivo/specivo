"""The polling fallback's back-off by job age, the hand-off registry's rules, and the beat entry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from specivo.services.speech import handoff, meeting_hooks
from specivo.services.speech.job_runner import EVENT_TASK
from specivo.services.speech.polling import LONGEST_INTERVAL, interval_for, is_due

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("age", "interval"),
    [
        (timedelta(minutes=1), timedelta(minutes=2)),
        (timedelta(minutes=9), timedelta(minutes=2)),
        (timedelta(minutes=10), timedelta(minutes=4)),
        (timedelta(minutes=45), timedelta(minutes=8)),
        (timedelta(minutes=90), timedelta(minutes=15)),
        (timedelta(hours=2), LONGEST_INTERVAL),
        (timedelta(hours=23), timedelta(minutes=30)),
    ],
)
def test_the_interval_grows_with_the_job_s_age_up_to_thirty_minutes(age: timedelta, interval: timedelta) -> None:
    assert interval_for(age) == interval


def test_a_job_never_polled_is_due() -> None:
    assert is_due(timedelta(hours=5), None, NOW)


def test_a_young_job_is_due_every_run_and_an_old_one_waits() -> None:
    two_minutes_ago = (NOW - timedelta(minutes=2)).timestamp()
    assert is_due(timedelta(minutes=3), two_minutes_ago, NOW)
    # One run's jitter early still counts as due.
    assert is_due(timedelta(minutes=3), (NOW - timedelta(seconds=110)).timestamp(), NOW)
    assert not is_due(timedelta(hours=3), two_minutes_ago, NOW)
    assert is_due(timedelta(hours=3), (NOW - timedelta(minutes=30)).timestamp(), NOW)


def test_the_registry_knows_the_v1_event_types_and_hands_job_ends_to_the_speech_task() -> None:
    meeting_hooks.install()
    registry = handoff.handlers()
    assert set(handoff.JOB_EVENTS) <= set(registry)
    assert {event: registry[event] for event in handoff.JOB_EVENTS} == dict.fromkeys(handoff.JOB_EVENTS, EVENT_TASK)
    # The other v1 events are verified and dropped: no task takes them.
    assert all(task is None for event, task in registry.items() if event not in handoff.JOB_EVENTS)


def test_a_handler_is_registered_and_overridden_without_leaking() -> None:
    meeting_hooks.install()
    before = handoff.handlers()
    with handoff.override({}):
        handoff.register_handler("job.succeeded", "specivo.tasks.example.take")
        assert handoff.handlers() == {"job.succeeded": "specivo.tasks.example.take"}
    assert handoff.handlers() == before
    assert handoff.handlers()["job.succeeded"] == EVENT_TASK


@pytest.mark.parametrize(("event", "task"), [("Job Succeeded", None), ("job.succeeded", "not a task; rm")])
def test_the_registry_refuses_names_that_are_not_event_types_or_tasks(event: str, task: str | None) -> None:
    with handoff.override({}), pytest.raises(ValueError):
        handoff.register_handler(event, task)


async def test_an_unknown_event_and_one_without_a_handler_are_dropped_before_valkey() -> None:
    with handoff.override({"job.succeeded": None}):
        unknown = handoff.HandOff("job.renamed", "e1", "webhook", {})
        assert await handoff.hand_off(unknown) is handoff.Outcome.UNKNOWN_EVENT
        known = handoff.HandOff("job.succeeded", "e2", "webhook", {"job": {"id": "j1", "status": "succeeded"}})
        assert await handoff.hand_off(known) is handoff.Outcome.NO_HANDLER


def test_the_poll_runs_every_two_minutes_from_beat() -> None:
    from specivo.tasks import celery_app

    entry = celery_app.conf.beat_schedule["poll-speech-jobs"]
    assert entry["task"] == "specivo.tasks.speech.poll_speech_jobs"
    assert entry["schedule"] == 120
    assert entry["task"] in celery_app.tasks
