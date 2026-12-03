"""Meeting tasks.

- expire_meeting_media: daily, delete the recordings of meetings held longer
  ago than their project's ``meeting_media_retention_days`` (transcripts stay;
  ``MeetingMediaService.expire``), and remove upload files a killed process
  left behind (``.media-*.part`` untouched for a day).
- probe_meeting_media: after an upload or replace, hand the recording to the
  isolated media worker (``specivo.tasks.media.probe_media_file``), with
  store_meeting_media_probe linked to store the result
  (``meeting_media_probe``).
- sweep_media_probes: hourly, queue the probe of recordings still ``pending``
  (a probe lost with a broker or media worker that was down, or recordings
  stored before the metadata existed).
"""

from __future__ import annotations

import logging
from datetime import timedelta

from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_EXPIRE_LOCK_KEY = "specivo:expire_meeting_media"
_EXPIRE_LOCK_TIMEOUT = 600  # seconds
# An upload file not written to for this long belongs to no upload any more (a killed process).
STALE_PART_AGE = timedelta(days=1)


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def expire_meeting_media(self) -> None:
    """Delete meeting recordings past their project's retention; the transcripts stay."""
    try:
        run_async(_expire_meeting_media_async())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Meeting media retention failed: %s", exc)
        raise self.retry(exc=exc)  # noqa: B904


async def _expire_meeting_media_async() -> int:
    from specivo.core.utils import utcnow
    from specivo.services.attachment_service import AttachmentService
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.services.meeting_media_store import sweep_stale_parts
    from specivo.tasks._async import task_session

    async with beat_lock(_EXPIRE_LOCK_KEY, _EXPIRE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Meeting media retention skipped: another worker holds the lock")
            return 0
        now = utcnow()
        async with task_session() as session:
            count = await MeetingMediaService().expire(session, now)
            await session.commit()
        if count:
            logger.info("Meeting media retention: deleted %d recordings", count)
        stale = sweep_stale_parts(AttachmentService.upload_dir(), now - STALE_PART_AGE)
        if stale:
            logger.info("Meeting media: removed %d unfinished uploads left behind", stale)
        return count


# ---------------------------------------------------------------------------
# Technical metadata (ffprobe)
# ---------------------------------------------------------------------------

#: How often beat runs the sweep; mirrored as a literal in ``specivo/tasks/__init__.py``.
PROBE_SWEEP_INTERVAL_SECONDS = 3600
#: A recording ``pending`` for this long lost its probe (or predates the metadata): the sweep queues it again.
PROBE_RETRY_AFTER = timedelta(minutes=10)
#: Probes the sweep queues per run.
PROBE_SWEEP_BATCH = 200


@celery_app.task(ignore_result=True, soft_time_limit=60, time_limit=90)
def probe_meeting_media(meeting_id: int, attachment_id: int) -> bool:
    """Hand the recording's file to the isolated media worker; its result is stored by the linked task.

    Does nothing when the meeting no longer holds *attachment_id* (replaced or
    deleted since). Returns whether a probe was queued.
    """
    from specivo.services.meeting_media_probe import PROBE_EXPIRES_SECONDS, stored_file
    from specivo.tasks._async import task_session
    from specivo.tasks.media import probe_media_file

    async def _find() -> str | None:
        async with task_session() as session:
            return await stored_file(session, meeting_id, attachment_id)

    disk_filename = run_async(_find())
    if disk_filename is None:
        return False
    probe_media_file.apply_async(
        args=[disk_filename],
        link=store_meeting_media_probe.s(meeting_id, attachment_id),
        expires=PROBE_EXPIRES_SECONDS,
    )
    return True


@celery_app.task(ignore_result=True, soft_time_limit=60, time_limit=90)
def store_meeting_media_probe(result: object, meeting_id: int, attachment_id: int) -> bool:
    """Store what the media worker found (validated again) while the meeting still holds that recording."""
    from specivo.services.meeting_media_probe import apply_result
    from specivo.tasks._async import task_session

    async def _store() -> bool:
        async with task_session() as session:
            stored = await apply_result(session, meeting_id, attachment_id, result)
            await session.commit()
            return stored

    return bool(run_async(_store()))


@celery_app.task(ignore_result=True, soft_time_limit=120, time_limit=150)
def sweep_media_probes() -> int:
    """Queue the probe of every recording still ``pending`` after :data:`PROBE_RETRY_AFTER`; how many."""
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_probe import due_for_probe, queue_probes
    from specivo.tasks._async import task_session

    async def _due() -> list[tuple[int, int]]:
        async with task_session() as session:
            return await due_for_probe(session, utcnow() - PROBE_RETRY_AFTER, PROBE_SWEEP_BATCH)

    due = run_async(_due())
    queued = queue_probes(due) if due else 0
    if queued:
        logger.info("Meeting media: queued %d probes still pending", queued)
    return queued
