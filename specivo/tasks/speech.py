"""Speech service tasks.

- poll_speech_jobs: every two minutes (beat ``poll-speech-jobs``), read the
  jobs Specivo still considers open and hand off those that ended
  (``specivo.services.speech.polling``). One run at a time; a run that finds
  another one running skips. Does nothing while no speech connection is on.
- send_speech_job: upload a meeting job's recording and create its job at the
  service, queued once the job's row is committed (``speech.job_runner.send``).
- take_speech_job_event: the end of a meeting job, from the webhook or the poll
  (registered in the hand-off, ``speech.meeting_hooks``): result, failure,
  clean-up at the service (``speech.job_runner.take_event``).
- sweep_speech_jobs: every ten minutes (beat ``sweep-speech-jobs``), send again
  the uploads a lost broker message left queued, retry the clean-up at the
  service, and drop the pending imports past their seven days
  (``speech.job_sweep``). One run at a time.
"""

from __future__ import annotations

import logging

from specivo.core.error_text import describe_error
from specivo.core.locks import LockUnavailableError, beat_lock
from specivo.services.speech import meeting_hooks  # noqa: F401 - registers the hand-off and the poll source
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

#: Mirrored as a literal in ``specivo/tasks/__init__.py`` (beat must not import settings).
POLL_INTERVAL_SECONDS = 120
_POLL_LOCK_KEY = "specivo:poll_speech_jobs"
_POLL_LOCK_TIMEOUT = 600  # seconds
#: Mirrored as a literal in ``specivo/tasks/__init__.py``.
SWEEP_INTERVAL_SECONDS = 600
_SWEEP_LOCK_KEY = "specivo:sweep_speech_jobs"
_SWEEP_LOCK_TIMEOUT = 900  # seconds


@celery_app.task(ignore_result=True, soft_time_limit=300, time_limit=360)
def poll_speech_jobs() -> int:
    """Poll the open speech jobs that are due; how many were handed off."""
    try:
        return int(run_async(_poll_speech_jobs_async()))
    except LockUnavailableError as exc:
        logger.warning("Speech job poll skipped: %s", describe_error(exc))
        return 0


async def _poll_speech_jobs_async() -> int:
    from specivo.core.utils import utcnow
    from specivo.services.speech.polling import SpeechPollService
    from specivo.tasks._async import task_session

    async with beat_lock(_POLL_LOCK_KEY, _POLL_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Speech job poll skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            report = await SpeechPollService().run(session, utcnow())
        if report.handed_off or report.timed_out or report.stopped:
            logger.info(
                "Speech job poll: %d open, %d read, %d handed off, %d timed out%s",
                report.open,
                report.polled,
                report.handed_off,
                report.timed_out,
                f", stopped ({report.stopped})" if report.stopped else "",
            )
        return report.handed_off


@celery_app.task(ignore_result=True, soft_time_limit=1800, time_limit=1860)
def send_speech_job(job_id: int) -> bool:
    """Upload a meeting job's recording and create its job at the service; whether it was sent now."""
    return bool(run_async(_send_speech_job_async(job_id)))


async def _send_speech_job_async(job_id: int) -> bool:
    from specivo.services.speech.job_runner import send
    from specivo.tasks._async import task_session

    async with task_session() as session:
        return await send(session, job_id)


@celery_app.task(ignore_result=True, soft_time_limit=1800, time_limit=1860)
def take_speech_job_event(message: dict) -> str:
    """Act on the end of a meeting job (a webhook's or a poll's hand-off); what was done."""
    outcome = str(run_async(_take_speech_job_event_async(message)))
    logger.info("Speech job event %s: %s", message.get("event_id") if isinstance(message, dict) else "?", outcome)
    return outcome


async def _take_speech_job_event_async(message: dict) -> str:
    from specivo.services.speech.job_runner import take_event
    from specivo.tasks._async import task_session

    if not isinstance(message, dict):
        return "bad_message"
    async with task_session() as session:
        return await take_event(session, message)


@celery_app.task(ignore_result=True, soft_time_limit=540, time_limit=580)
def sweep_speech_jobs() -> int:
    """Resend lost uploads, retry the clean-ups, expire pending imports; how many rows it acted on."""
    try:
        return int(run_async(_sweep_speech_jobs_async()))
    except LockUnavailableError as exc:
        logger.warning("Speech job sweep skipped: %s", describe_error(exc))
        return 0


async def _sweep_speech_jobs_async() -> int:
    from specivo.core.utils import utcnow
    from specivo.services.speech.job_sweep import sweep
    from specivo.tasks._async import task_session

    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            return 0
        async with task_session() as session:
            report = await sweep(session, utcnow())
        if report.total:
            logger.info(
                "Speech job sweep: %d resent, %d cleaned, %d imports expired",
                report.resent,
                report.cleaned,
                report.expired,
            )
        return report.total
