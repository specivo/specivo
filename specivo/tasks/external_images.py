"""Celery tasks for the copy mode of the external images setting: copy one image, sweep unused copies.

The work itself lives in :mod:`specivo.services.external_image_copies`. Only
these tasks download anything; a request never does. The beat dispatcher
queues a small batch of copies each minute; each copy is one try.
"""

from __future__ import annotations

import logging
from datetime import datetime

from celery.exceptions import SoftTimeLimitExceeded

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import raise_named, run_async, task_session

logger = logging.getLogger(__name__)

#: The fetch has its own 30-second deadline; the limits only catch a hang around it.
SOFT_TIME_LIMIT_SECONDS = 90
TIME_LIMIT_SECONDS = 120
_SWEEP_LOCK_KEY = "specivo:sweep-external-image-copies"
_SWEEP_LOCK_TIMEOUT = 600


_DISPATCH_LOCK_KEY = "specivo:dispatch-external-image-copies"
_DISPATCH_LOCK_TIMEOUT = 55


@celery_app.task(ignore_result=True, soft_time_limit=SOFT_TIME_LIMIT_SECONDS, time_limit=TIME_LIMIT_SECONDS)
def copy_external_image(key: str, dispatched_until: str) -> None:
    """Make one try at copying the image of *key*, as dispatched (see :func:`dispatch_external_image_copies`).

    A retry is not queued from here: the try sets the row's next time, and the
    dispatcher hands it out again once that time has come.
    """
    from specivo.services.external_image_copies import run_copy

    async def _run() -> None:
        async with task_session() as session:
            await run_copy(session, key, datetime.fromisoformat(dispatched_until))
            await session.commit()

    try:
        run_async(_run())
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - re-raised by name: the message can quote the image URL
        raise_named(exc)


@celery_app.task(ignore_result=True)
def dispatch_external_image_copies() -> None:
    """Every minute: hand the worker the next ``EXTERNAL_IMAGE_COPY_BATCH`` due copies, and no more.

    The drain rate of waiting copies is fixed here, not with a task rate limit
    (which would hold the tasks in the shared worker, in front of mail and
    notifications).
    """
    from specivo.core.config import get_settings
    from specivo.services.external_image_copies import dispatch_due

    async def _run() -> list[tuple[str, datetime]]:
        async with beat_lock(_DISPATCH_LOCK_KEY, _DISPATCH_LOCK_TIMEOUT) as acquired:
            if not acquired:
                return []
            async with task_session() as session:
                due = await dispatch_due(session, get_settings().external_image_copy_batch)
                await session.commit()
                return due

    for key, until in run_async(_run()):
        try:
            copy_external_image.delay(key, until.isoformat())
        except Exception as exc:  # noqa: BLE001 - the row is dispatched again once its hold runs out
            logger.warning("Could not queue an external image copy: %s", describe_error(exc))


@celery_app.task(ignore_result=True)
def sweep_external_image_copies() -> None:
    """Delete copies nobody asked for in a month whose URL no text holds any more."""
    from specivo.services.external_image_copies import sweep_unused_copies

    async def _run() -> int:
        async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
            if not acquired:
                return 0
            async with task_session() as session:
                deleted = await sweep_unused_copies(session)
                await session.commit()
                return deleted

    deleted = run_async(_run())
    if deleted:
        logger.info("External image copies sweep deleted %d unused copies", deleted)
