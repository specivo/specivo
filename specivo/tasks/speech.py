"""Speech service tasks.

- poll_speech_jobs: every two minutes (beat ``poll-speech-jobs``), read the
  jobs Specivo still considers open and hand off those that ended
  (``specivo.services.speech.polling``). One run at a time; a run that finds
  another one running skips. Does nothing while no speech connection is on.
"""

from __future__ import annotations

import logging

from specivo.core.error_text import describe_error
from specivo.core.locks import LockUnavailableError, beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

#: Mirrored as a literal in ``specivo/tasks/__init__.py`` (beat must not import settings).
POLL_INTERVAL_SECONDS = 120
_POLL_LOCK_KEY = "specivo:poll_speech_jobs"
_POLL_LOCK_TIMEOUT = 600  # seconds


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
