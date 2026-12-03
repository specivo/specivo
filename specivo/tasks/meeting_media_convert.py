"""Meeting media conversion tasks, on the default queue (``specivo.services.meeting_media_convert``).

- convert_meeting_media: after an upload, a replace, a retry or the sweep,
  hand the recording to the isolated media worker
  (``specivo.tasks.media.convert_media_file``) and queue
  collect_meeting_media_conversion. Without a media worker that has ffmpeg
  the recording is marked ``unavailable`` (nothing plays; the reason is shown) instead.
- collect_meeting_media_conversion: pick up the media worker's result from
  Valkey (bounded and schema-checked, like the probe's), copy and check the
  converted file (``meeting_media_output``) and store it as the meeting's
  audio copy; purge the upload at once when the project's delay is 0.
- sweep_media_conversions: hourly, give up conversions past their attempts,
  queue again those lost or failed for a reason that may pass and, while a
  converter is ready, those unavailable and those stored while conversion
  was off; remove output directories nobody collected.
- purge_meeting_media_originals: hourly, delete the uploads of converted
  recordings past their project's delay (``MeetingMediaService.purge_originals``).

Every task does nothing while conversion is off, except collecting a result
already on its way (a copy finished is kept).
"""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path

from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

#: How often beat runs the sweep and the purge; mirrored as a literal in ``specivo/tasks/__init__.py``.
SWEEP_INTERVAL_SECONDS = 3600
#: Conversions the sweep queues per run.
SWEEP_BATCH = 50
#: How often the collecting task looks for a result: after 10 s, doubling up to a minute.
COLLECT_FIRST_DELAY = 10
COLLECT_MAX_DELAY = 60
#: Past the longest a conversion can wait and run, an output directory belongs to no conversion any more.
STALE_OUTPUT_MARGIN_SECONDS = 3600


def collect_max_tries() -> int:
    """Looks before the collector gives up: the queue wait plus the longest conversion, a minute apart."""
    from specivo.core.media_tools import get_media_tool_settings
    from specivo.services.meeting_media_convert import CONVERT_EXPIRES_SECONDS

    return (CONVERT_EXPIRES_SECONDS + get_media_tool_settings().ffmpeg_timeout_seconds) // COLLECT_MAX_DELAY + 10


def _unavailable_reason() -> str | None:
    from specivo.services.media_tools_status import converter_unavailable
    from specivo.tasks import MEDIA_QUEUE

    return converter_unavailable(str(celery_app.conf.broker_url), MEDIA_QUEUE)


def _ceiling() -> int:
    from specivo.core.media_tools import get_media_tool_settings

    return get_media_tool_settings().ffmpeg_timeout_seconds


def stale_output_seconds() -> int:
    """How old an output directory must be to be swept: the queue wait, the longest run, and a margin."""
    from specivo.services.meeting_media_convert import CONVERT_EXPIRES_SECONDS

    return CONVERT_EXPIRES_SECONDS + _ceiling() + STALE_OUTPUT_MARGIN_SECONDS


def _output_base() -> Path:
    from specivo.core.media_tools import get_media_tool_settings

    return Path(get_media_tool_settings().media_output_dir)


@celery_app.task(ignore_result=True, soft_time_limit=60, time_limit=90)
def convert_meeting_media(meeting_id: int, attachment_id: int) -> bool:
    """Hand the recording to the isolated media worker and schedule the collection; whether it was queued."""
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_convert import CONVERT_EXPIRES_SECONDS, claim, mark_unavailable
    from specivo.services.meeting_media_settings import conversion_on
    from specivo.tasks._async import task_session
    from specivo.tasks.media import convert_media_file

    reason = _unavailable_reason()
    task_id = str(uuid.uuid4())

    async def _claim() -> str | None:
        async with task_session() as session:
            if not await conversion_on(session):
                return None
            if reason is not None:
                if reason != "busy":
                    await mark_unavailable(session, meeting_id, attachment_id, reason, utcnow())
                    await session.commit()
                return None
            name = await claim(session, meeting_id, attachment_id, task_id, utcnow(), ceiling_seconds=_ceiling())
            await session.commit()
            return name

    disk_filename = run_async(_claim())
    if disk_filename is None:
        if reason is not None:
            logger.info("Meeting media: no converter (%s); the recording of meeting %d waits", reason, meeting_id)
        return False
    convert_media_file.apply_async(args=[disk_filename], task_id=task_id, expires=CONVERT_EXPIRES_SECONDS)
    collect_meeting_media_conversion.apply_async(
        args=[task_id, meeting_id, attachment_id], countdown=COLLECT_FIRST_DELAY
    )
    return True


async def finish(task_id: str, meeting_id: int, attachment_id: int, raw: dict) -> bool:
    """Store the result *raw* of *task_id* in a session of its own (``MeetingMediaService.finish_conversion``)."""
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.tasks._async import task_session

    async with task_session() as session:
        outcome = await MeetingMediaService().finish_conversion(
            session, task_id, meeting_id, attachment_id, raw, utcnow(), output_base=_output_base()
        )
        try:
            await session.commit()
        except BaseException:
            outcome.discard()
            raise
        return outcome.stored


@celery_app.task(bind=True, ignore_result=True, max_retries=None, soft_time_limit=300, time_limit=330)
def collect_meeting_media_conversion(self, task_id: str, meeting_id: int, attachment_id: int) -> bool:
    """Store the media worker's result for *task_id* once it is there; look again later while it is not.

    Gives up quietly after :func:`collect_max_tries` looks: the recording stays
    ``converting``, and the sweep queues the conversion again. The task's
    output directory is removed whatever happens once a result was taken.
    """
    from specivo.services.meeting_media_output import remove_output_dir
    from specivo.tasks.meetings import take_result

    result = take_result(task_id)
    if result is None:
        if self.request.retries >= collect_max_tries():
            logger.info("Meeting media: no conversion result for meeting %d; the sweep will try again", meeting_id)
            remove_output_dir(_output_base(), task_id)
            return False
        raise self.retry(countdown=min(COLLECT_FIRST_DELAY * 2**self.request.retries, COLLECT_MAX_DELAY))
    try:
        return bool(run_async(finish(task_id, meeting_id, attachment_id, result)))
    finally:
        remove_output_dir(_output_base(), task_id)


@celery_app.task(ignore_result=True, soft_time_limit=120, time_limit=150)
def sweep_media_conversions() -> int:
    """Give up, queue again and backfill conversions (``meeting_media_convert``); how many were queued."""
    from specivo.core.media_tools import get_media_tool_settings
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_convert import due_for_conversion, give_up, mark_pending, queue_conversions
    from specivo.services.meeting_media_output import sweep_output_dirs
    from specivo.services.meeting_media_settings import conversion_on
    from specivo.tasks._async import task_session

    sweep_output_dirs(_output_base(), time.time() - stale_output_seconds())
    ceiling = get_media_tool_settings().ffmpeg_timeout_seconds
    ready = _unavailable_reason() is None

    async def _due() -> list[tuple[int, int]]:
        now = utcnow()
        async with task_session() as session:
            if not await conversion_on(session):
                return []
            given_up = await give_up(session, now, ceiling)
            due = await due_for_conversion(session, now, SWEEP_BATCH, ceiling_seconds=ceiling, converter_ready=ready)
            await mark_pending(session, due, now)
            await session.commit()
        if given_up:
            logger.warning("Meeting media: gave up the conversion of %d recordings", given_up)
        return due

    due = run_async(_due())
    queued = queue_conversions(due) if due else 0
    if queued:
        logger.info("Meeting media: queued %d conversions", queued)
    return queued


@celery_app.task(ignore_result=True, soft_time_limit=300, time_limit=330)
def purge_meeting_media_originals() -> int:
    """Delete the uploads of converted recordings past their project's delay; how many."""
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.tasks._async import task_session

    async def _purge() -> int:
        async with task_session() as session:
            purged = await MeetingMediaService().purge_originals(session, utcnow())
            await session.commit()
            return purged

    purged = int(run_async(_purge()))
    if purged:
        logger.info("Meeting media: deleted %d originals past their delay", purged)
    return purged
