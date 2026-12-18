"""Celery tasks that keep glossary mentions in step with a project's curated terms.

Tasks:
- rematch_glossary: match every issue and wiki page of one project again
  (``glossary_rematch.run_rematch``). Queued after a glossary change commits,
  and by the worker-start backfill. One run per project at a time; a run
  that fails is retried, and its finished batches stay done.
- queue_glossary_backfill: queue a rematch of every project whose glossary
  changed since its last complete run (once at worker start; matcher
  upgrades and missed queues).
"""

from __future__ import annotations

import logging
from typing import Any

from celery.signals import worker_ready

from specivo.core.constants import CELERY_MAX_RETRIES
from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)

_BACKFILL_LOCK_KEY = "specivo:queue_glossary_backfill"
_BACKFILL_LOCK_TIMEOUT = 300  # seconds; it only compares fingerprints and queues tasks
_RETRY_DELAY = 60


@celery_app.task(bind=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=_RETRY_DELAY)
def rematch_glossary(self, project_id: int) -> dict[str, Any]:
    """Match every source of *project_id* against its curated terms again (idempotent)."""
    try:
        result: dict[str, Any] = run_async(_rematch_async(int(project_id)))
    except Exception as exc:
        logger.warning("Glossary rematch of project %s failed: %s", project_id, exc)
        raise self.retry(exc=exc) from exc
    return result


async def _rematch_async(project_id: int) -> dict[str, Any]:
    from specivo.services import acting_principal
    from specivo.services.glossary_rematch import run_rematch

    # Queued after somebody's glossary change, but nobody starts the run itself: autonomous.
    with acting_principal.autonomous():
        async with task_session() as session:
            try:
                return await run_rematch(session, project_id)
            except Exception:
                await session.rollback()
                raise


@celery_app.task
def queue_glossary_backfill() -> list[int]:
    """Queue a rematch of every project whose glossary changed since its last complete run."""
    queued: list[int] = run_async(_backfill_async())
    return queued


async def _backfill_async() -> list[int]:
    from specivo.services.glossary_rematch import dispatch_rematch, stale_project_ids

    async with beat_lock(_BACKFILL_LOCK_KEY, _BACKFILL_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Glossary backfill skipped: another worker holds the lock")
            return []
        async with task_session() as session:
            project_ids = await stale_project_ids(session)
    return [project_id for project_id in project_ids if dispatch_rematch(project_id)]


@worker_ready.connect
def _queue_backfill_at_start(**_kwargs: Any) -> None:
    """Queue the backfill once when a worker starts (not in the media worker, which has no database)."""
    from specivo.tasks import MEDIA_WORKER

    if MEDIA_WORKER:
        return
    try:
        queue_glossary_backfill.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - a start-up step must not stop the worker
        logger.warning("Could not queue the glossary backfill at worker start: %s", describe_error(exc))
