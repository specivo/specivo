"""The polling fallback: read the jobs Specivo still considers open and hand off those that ended.

It runs every two minutes (Celery beat, ``poll-speech-jobs``) in both receiver
modes: with ``poll`` it is how results come back, with ``webhook`` it catches
an event that never arrived. It runs also while the connection is off (the
switch stops new jobs, not the results of jobs already sent), and does
nothing without a readable key, or until a feature registers where its open
jobs are (:func:`register_open_jobs_source`; the meeting jobs do).

**Back-off per job,** by its age (:func:`interval_for`): every run (2 minutes)
for the first 10 minutes, then every 4, 8 and 15 minutes, and from two hours on
every 30 minutes. The time of a job's last poll is kept in Valkey
(:data:`LAST_POLL_PREFIX`); without Valkey every open job is due. A job open
for longer than :data:`GIVE_UP_AFTER` (24 hours) is read once more and, if it
has not ended, handed off as failed with the code ``timed_out``; a job the service no longer knows (404) as failed with
``not_found``. A job that ended goes through the same hand-off as a webhook
(:mod:`.handoff`), so it is handed off once whichever comes first.

A run stops early, and the rest wait for the next one, when the service is
unreachable, asks Specivo to slow down (``429``, ``503``) or refuses the key
(``401``, ``403``). Its client does not retry: the next run is the retry. The
database transaction ends once the open jobs are read, so no connection is
held idle in a transaction during the calls to the service. At most
:data:`MAX_JOBS_PER_RUN` jobs are read per run.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.error_text import describe_error
from specivo.core.redis import REDIS_ERRORS, get_redis
from specivo.services.speech import handoff
from specivo.services.speech.client import (
    RetryPolicy,
    SpeechApiError,
    SpeechClient,
    SpeechError,
    SpeechUnreachableError,
)
from specivo.services.speech.connection import get_connection, make_client, read_api_key

logger = logging.getLogger(__name__)

GIVE_UP_AFTER = timedelta(hours=24)
MAX_JOBS_PER_RUN = 200
LAST_POLL_PREFIX = "speech:poll-last:"
LAST_POLL_TTL_SECONDS = 25 * 3600
#: Up to each age, how long to wait between two polls of a job; past the last, :data:`LONGEST_INTERVAL`.
SCHEDULE: tuple[tuple[timedelta, timedelta], ...] = (
    (timedelta(minutes=10), timedelta(minutes=2)),
    (timedelta(minutes=30), timedelta(minutes=4)),
    (timedelta(hours=1), timedelta(minutes=8)),
    (timedelta(hours=2), timedelta(minutes=15)),
)
LONGEST_INTERVAL = timedelta(minutes=30)
#: Slack under a run's own cadence, so a job due "in two minutes" is not missed by a run a second early.
_SLACK = timedelta(seconds=20)
_STOP_STATUSES = frozenset({401, 403, 429, 503})


@dataclass(frozen=True, slots=True)
class OpenJob:
    """A job Specivo submitted and has no final result for: the service's id and when it was submitted."""

    service_job_id: str
    submitted_at: datetime


#: Returns the open jobs of one feature (it reads them in *session*).
OpenJobsSource = Callable[[AsyncSession], Awaitable[Iterable[OpenJob]]]
_sources: list[OpenJobsSource] = []


def register_open_jobs_source(source: OpenJobsSource) -> None:
    """Add a feature's open jobs to what the poll reads (once per source)."""
    if source not in _sources:
        _sources.append(source)


@contextmanager
def override_sources(*sources: OpenJobsSource) -> Iterator[None]:
    """Replace the sources for a test; restored on exit."""
    saved = list(_sources)
    _sources[:] = list(sources)
    try:
        yield
    finally:
        _sources[:] = saved


@dataclass(slots=True)
class PollReport:
    """What one run did."""

    open: int = 0
    polled: int = 0
    handed_off: int = 0
    timed_out: int = 0
    stopped: str | None = None
    outcomes: list[str] = field(default_factory=list)


def interval_for(age: timedelta) -> timedelta:
    """How long to wait between two polls of a job of *age*."""
    for upto, interval in SCHEDULE:
        if age < upto:
            return interval
    return LONGEST_INTERVAL


def is_due(age: timedelta, last_polled_at: float | None, now: datetime) -> bool:
    """Whether a job of *age*, last polled at *last_polled_at* (Unix seconds), should be read in this run."""
    if last_polled_at is None:
        return True
    return now.timestamp() - last_polled_at >= (interval_for(age) - _SLACK).total_seconds()


async def _open_jobs(session: AsyncSession) -> list[OpenJob]:
    jobs: dict[str, OpenJob] = {}
    for source in _sources:
        for job in await source(session):
            jobs.setdefault(job.service_job_id, job)
    return sorted(jobs.values(), key=lambda job: job.submitted_at)[:MAX_JOBS_PER_RUN]


async def _last_polls(jobs: list[OpenJob]) -> dict[str, float]:
    if not jobs:
        return {}
    try:
        redis = await get_redis()
        values = await redis.mget([f"{LAST_POLL_PREFIX}{job.service_job_id}" for job in jobs])
    except REDIS_ERRORS as exc:
        logger.warning("Speech poll: last poll times unavailable, polling every open job: %s", describe_error(exc))
        return {}
    out: dict[str, float] = {}
    for job, value in zip(jobs, values, strict=True):
        try:
            if value is not None:
                out[job.service_job_id] = float(value)
        except TypeError, ValueError:
            continue
    return out


async def _remember_poll(job_id: str, now: datetime) -> None:
    try:
        redis = await get_redis()
        await redis.set(f"{LAST_POLL_PREFIX}{job_id}", str(now.timestamp()), ex=LAST_POLL_TTL_SECONDS)
    except REDIS_ERRORS as exc:
        logger.debug("Speech poll: could not keep the poll time of %s: %s", job_id, describe_error(exc))


def _failed(job_id: str, code: str, message: str) -> handoff.HandOff:
    job: dict[str, Any] = {
        "id": job_id,
        "status": "failed",
        "error": {"code": code, "message": message, "retryable": False},
    }
    return handoff.HandOff(event_type="job.failed", event_id=f"poll:{job_id}:{code}", source="poll", data={"job": job})


def _ended(job: dict[str, Any]) -> handoff.HandOff | None:
    status = job.get("status")
    if status not in handoff.FINAL_STATUSES:
        return None
    return handoff.HandOff(
        event_type=f"job.{status}", event_id=f"poll:{job.get('id')}:{status}", source="poll", data={"job": job}
    )


class SpeechPollService:
    """One run of the polling fallback (see the module docstring)."""

    async def run(self, session: AsyncSession, now: datetime) -> PollReport:
        report = PollReport()
        row = await get_connection(session)
        if row is None:
            return report
        try:
            api_key = read_api_key(row)
        except secret_box.SecretUnreadableError:
            logger.warning("Speech poll skipped: the API key is unreadable (SECRET_KEY changed?)")
            return report
        base_url = row.base_url
        jobs = await _open_jobs(session)
        await session.commit()  # read-only so far; nothing stays open during the calls below
        report.open = len(jobs)
        if not jobs or api_key is None:
            return report
        last = await _last_polls(jobs)
        async with make_client(base_url, api_key, retry=RetryPolicy(attempts=1)) as client:
            for job in jobs:
                if not await self._one(client, job, last.get(job.service_job_id), now, report):
                    break
        return report

    async def _one(
        self, client: SpeechClient, job: OpenJob, last: float | None, now: datetime, report: PollReport
    ) -> bool:
        """Poll one job if due; False to stop the run."""
        if await handoff.is_final_claimed(job.service_job_id):
            return True
        age = now - job.submitted_at
        if age <= GIVE_UP_AFTER and not is_due(age, last, now):
            return True
        try:
            resource = await client.get_job(job.service_job_id)
        except SpeechApiError as exc:
            return await self._api_error(job, exc, report)
        except SpeechUnreachableError:
            report.stopped = "unreachable"
            return False
        except (SpeechError, ValueError) as exc:
            logger.warning("Speech poll of job %s failed: %s", job.service_job_id, describe_error(exc))
            return True
        report.polled += 1
        await _remember_poll(job.service_job_id, now)
        event = _ended(resource)
        if event is None and age > GIVE_UP_AFTER:
            event = _failed(job.service_job_id, "timed_out", "No result within 24 hours")
            return await self._hand_off(event, report, timed_out=True)
        return True if event is None else await self._hand_off(event, report)

    async def _api_error(self, job: OpenJob, exc: SpeechApiError, report: PollReport) -> bool:
        if exc.status in _STOP_STATUSES:
            report.stopped = exc.code
            return False
        if exc.status == 404:
            event = _failed(job.service_job_id, "not_found", "The service no longer has the job")
            return await self._hand_off(event, report)
        logger.warning("Speech poll of job %s answered %d %s", job.service_job_id, exc.status, exc.code)
        return True

    @staticmethod
    async def _hand_off(event: handoff.HandOff, report: PollReport, *, timed_out: bool = False) -> bool:
        try:
            outcome = await handoff.hand_off(event)
        except handoff.HandOffError as exc:
            logger.warning("Speech poll: %s not handed off now: %s", event.event_id, exc)
            report.stopped = "broker"
            return False
        report.outcomes.append(f"{event.event_id}:{outcome}")
        if outcome is handoff.Outcome.QUEUED:
            report.handed_off += 1
            report.timed_out += timed_out
        return True
