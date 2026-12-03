"""Meeting tasks.

- expire_meeting_media: daily, delete the recordings of meetings held longer
  ago than their project's ``meeting_media_retention_days`` (transcripts stay;
  ``MeetingMediaService.expire``).
"""

from __future__ import annotations

import logging

from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_EXPIRE_LOCK_KEY = "specivo:expire_meeting_media"
_EXPIRE_LOCK_TIMEOUT = 600  # seconds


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
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.tasks._async import task_session

    async with beat_lock(_EXPIRE_LOCK_KEY, _EXPIRE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Meeting media retention skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            count = await MeetingMediaService().expire(session, utcnow())
            await session.commit()
        if count:
            logger.info("Meeting media retention: deleted %d recordings", count)
        return count
