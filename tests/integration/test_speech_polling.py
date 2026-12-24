"""The polling fallback against the fake service: open jobs that ended are handed off once, with back-off.

With ``poll`` mode nothing is registered at the service and the open jobs a
feature reports are read; a job that ended is handed off like a webhook, a job
open for longer than a day as ``timed_out``, one the service no longer knows
as ``not_found``. A job polled lately waits for its interval, a busy service
stops the run, and a job whose end a webhook already handed off is skipped.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.utils import utcnow
from specivo.models.speech_connection import SPEECH_API_KEY_PURPOSE, SPEECH_CONNECTION_ID, SpeechConnection
from specivo.services.speech import handoff, polling
from specivo.services.speech.polling import OpenJob, SpeechPollService
from tests.fixtures.speech_service import BASE_URL, VALID_KEY, FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TASK = "specivo.tasks.example.take_speech_result"


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    queued: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(handoff, "_send", lambda name, message: queued.append((name, message)))
    with handoff.override({**handoff.handlers(), **dict.fromkeys(handoff.JOB_EVENTS, TASK)}):
        yield queued


async def _connect(db: AsyncSession, *, enabled: bool = True, mode: str = "poll") -> SpeechConnection:
    row = SpeechConnection(
        id=SPEECH_CONNECTION_ID,
        base_url=BASE_URL,
        api_key_encrypted=secret_box.encrypt(VALID_KEY, SPEECH_API_KEY_PURPOSE),
        receiver_mode=mode,
        enabled=enabled,
    )
    db.add(row)
    await db.commit()
    return row


class Source:
    """A feature's open jobs, as the meeting jobs will report them."""

    def __init__(self) -> None:
        self.jobs: list[OpenJob] = []

    def add(self, job_id: str, age: timedelta, now: datetime) -> None:
        self.jobs.append(OpenJob(service_job_id=job_id, submitted_at=now - age))

    async def __call__(self, session: AsyncSession) -> list[OpenJob]:
        return list(self.jobs)


@pytest.fixture
def source() -> Iterator[Source]:
    jobs = Source()
    with polling.override_sources(jobs):
        yield jobs


async def test_nothing_runs_without_a_connection(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    now = utcnow()
    source.add(fake_speech.add_job("succeeded")["id"], timedelta(minutes=3), now)
    assert (await SpeechPollService().run(db_session, now)).open == 0
    assert fake_speech.calls == [] and sent == []


async def test_a_switched_off_connection_still_takes_the_results_of_jobs_sent(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session, enabled=False)
    now = utcnow()
    source.add(fake_speech.add_job("succeeded")["id"], timedelta(minutes=3), now)
    assert (await SpeechPollService().run(db_session, now)).handed_off == 1
    assert [message["event_type"] for _task, message in sent] == ["job.succeeded"]


async def test_ended_jobs_are_handed_off_and_running_ones_wait(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    done = fake_speech.add_job("running")
    fake_speech.finish_job(done["id"])
    running = fake_speech.add_job("running")
    cancelled = fake_speech.add_job("cancelled")
    for job in (done, running, cancelled):
        source.add(job["id"], timedelta(minutes=3), now)

    report = await SpeechPollService().run(db_session, now)
    assert (report.open, report.polled, report.handed_off) == (3, 3, 2)
    by_type = {message["event_type"]: message for _task, message in sent}
    assert set(by_type) == {"job.succeeded", "job.cancelled"}
    assert by_type["job.succeeded"]["source"] == "poll"
    assert by_type["job.succeeded"]["data"]["job"]["result"]["transcript_id"]

    # The ended jobs are claimed: the next run reads only the running one (and only once it is due).
    fake_speech.calls.clear()
    again = await SpeechPollService().run(db_session, now + timedelta(minutes=2))
    assert again.handed_off == 0
    assert [c.path for c in fake_speech.calls] == [f"/v1/jobs/{running['id']}"]


async def test_a_job_polled_lately_waits_for_its_interval(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    job = fake_speech.add_job("running")
    source.add(job["id"], timedelta(hours=3), now)
    await SpeechPollService().run(db_session, now)
    assert len(fake_speech.calls) == 1
    await SpeechPollService().run(db_session, now + timedelta(minutes=10))
    assert len(fake_speech.calls) == 1
    await SpeechPollService().run(db_session, now + timedelta(minutes=30))
    assert len(fake_speech.calls) == 2


async def test_a_job_open_for_a_day_is_read_once_more_then_handed_off_as_timed_out(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    job = fake_speech.add_job("running")
    source.add(job["id"], timedelta(hours=24, minutes=1), now)
    report = await SpeechPollService().run(db_session, now)
    assert report.timed_out == 1
    assert [c.path for c in fake_speech.calls] == [f"/v1/jobs/{job['id']}"]
    [(_task, message)] = sent
    assert message["event_type"] == "job.failed"
    assert message["data"]["job"]["error"]["code"] == "timed_out"
    # The claim is taken: the next run neither asks nor hands off again.
    again = await SpeechPollService().run(db_session, now + timedelta(hours=1))
    assert again.timed_out == 0 and len(sent) == 1 and len(fake_speech.calls) == 1


async def test_a_job_that_ended_just_before_the_give_up_keeps_its_real_result(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    job = fake_speech.add_job("running")
    fake_speech.finish_job(job["id"])
    source.add(job["id"], timedelta(hours=25), now)
    report = await SpeechPollService().run(db_session, now)
    assert report.timed_out == 0 and report.handed_off == 1
    assert [message["event_type"] for _task, message in sent] == ["job.succeeded"]


@pytest.mark.parametrize(("status", "code"), [(401, "unauthorized"), (403, "insufficient_scope")])
async def test_a_refused_key_stops_the_run(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list, status: int, code: str
) -> None:
    await _connect(db_session)
    now = utcnow()
    for _ in range(3):
        source.add(fake_speech.add_job("running")["id"], timedelta(minutes=5), now)
    fake_speech.fail_next("/v1/jobs", status, code, times=3)
    report = await SpeechPollService().run(db_session, now)
    assert report.stopped == code and len(fake_speech.calls) == 1


async def test_a_job_the_service_forgot_is_handed_off_as_not_found(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    source.add("0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8", timedelta(minutes=5), now)
    await SpeechPollService().run(db_session, now)
    [(_task, message)] = sent
    assert message["data"]["job"]["error"]["code"] == "not_found"


async def test_a_busy_service_stops_the_run(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session)
    now = utcnow()
    for _ in range(3):
        job = fake_speech.add_job("running")
        fake_speech.finish_job(job["id"])
        source.add(job["id"], timedelta(minutes=5), now)
    fake_speech.fail_next("/v1/jobs", 429, "rate_limited", retry_after=120, times=1)
    report = await SpeechPollService().run(db_session, now)
    assert report.stopped == "rate_limited"
    assert sent == [] and len(fake_speech.calls) == 1


async def test_a_job_a_webhook_already_handed_off_is_skipped(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session, mode="webhook")
    now = utcnow()
    job = fake_speech.add_job("running")
    fake_speech.finish_job(job["id"])
    event = handoff.HandOff("job.succeeded", "evt-1", "webhook", {"job": dict(fake_speech.jobs[job["id"]])})
    assert await handoff.hand_off(event) is handoff.Outcome.QUEUED
    source.add(job["id"], timedelta(minutes=5), now)
    report = await SpeechPollService().run(db_session, now)
    assert report.polled == 0 and fake_speech.calls == [] and len(sent) == 1


async def test_in_poll_mode_no_webhook_is_registered(
    db_session: AsyncSession, fake_speech: FakeSpeechService, source: Source, sent: list
) -> None:
    await _connect(db_session, mode="poll")
    now = utcnow()
    job = fake_speech.add_job("running")
    fake_speech.finish_job(job["id"], "failed")
    source.add(job["id"], timedelta(minutes=1), now)
    await SpeechPollService().run(db_session, now)
    assert fake_speech.endpoints == {}
    assert [message["event_type"] for _task, message in sent] == ["job.failed"]
