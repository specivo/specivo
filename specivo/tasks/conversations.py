"""Conversation tasks.

- sweep_conversation_orphans: nightly, run the conversations orphan sweep
  (``conversations.api.sweep_orphans``) and write what it found as audit
  events: ``conversation_orphan_found`` for a conversation whose project or
  owner is gone and for a member row of a deleted user (reported only),
  ``conversation_access_repaired`` for a meeting conversation whose access or
  members had drifted from the meeting's (repaired in the same transaction),
  and ``conversation_orphan_found`` for a passage link whose passage is gone
  or in another conversation (reported only).
  Details hold ids and the finding, never text.
- ensure_conversation_partitions: daily, and once when a worker starts:
  for each conversation kind in use, its month partitions from the current
  month to three ahead, and the months waiting in its default partition
  (``specivo.services.conversation_partitions``). Audited as
  ``conversation_partitions_created`` when it created any.
- sweep_request_gaps: every five minutes, tell people of the client requests
  that wait too long (``specivo.services.chat_request_reminders``).
"""

from __future__ import annotations

import logging

from celery.signals import worker_ready

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import MEDIA_WORKER, celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_conversation_orphans"
_SWEEP_LOCK_TIMEOUT = 1800  # seconds
_GAPS_LOCK_KEY = "specivo:sweep_request_gaps"
_GAPS_LOCK_TIMEOUT = 600  # seconds


@celery_app.task(bind=True, max_retries=1, default_retry_delay=300)
def sweep_conversation_orphans(self) -> None:
    """Report conversation orphans and repair drifted meeting access; see the module docstring."""
    try:
        run_async(_sweep_async())
    except Exception as exc:
        logger.warning("Conversation orphan sweep failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _sweep_async() -> int:
    from specivo.services import acting_principal
    from specivo.services.conversation_orphans import sweep_and_audit
    from specivo.tasks._async import task_session

    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Conversation orphan sweep skipped: another worker holds the lock")
            return 0
        with acting_principal.autonomous():
            async with task_session() as session:
                found = await sweep_and_audit(session, commit=True)
                await session.commit()
    if found:
        logger.info("Conversation orphan sweep: %d findings", found)
    return found


@celery_app.task(bind=True, max_retries=1, default_retry_delay=300)
def ensure_conversation_partitions(self) -> None:
    """Create the month partitions of the conversation kinds in use; see the module docstring."""
    try:
        run_async(_ensure_partitions_async())
    except Exception as exc:
        logger.warning("Conversation partition maintenance failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _ensure_partitions_async() -> dict[str, list[str]]:
    from specivo.services import acting_principal
    from specivo.services.conversation_partitions import ensure_and_audit
    from specivo.tasks._async import task_session

    with acting_principal.autonomous():
        async with task_session() as session:
            created = await ensure_and_audit(session, commit=True)
            await session.commit()
    return created


@celery_app.task(max_retries=0)
def sweep_request_gaps() -> None:
    """Remind of the client requests that wait too long; what fails is tried again by the next run."""
    try:
        run_async(_sweep_gaps_async())
    except Exception as exc:  # noqa: BLE001 - the next run is five minutes away
        logger.warning("Request reminder sweep failed: %s", describe_error(exc))


async def _sweep_gaps_async() -> int:
    from specivo.services import acting_principal
    from specivo.services.chat_request_reminders import sweep
    from specivo.tasks._async import task_session

    async with beat_lock(_GAPS_LOCK_KEY, _GAPS_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Request reminder sweep skipped: another worker holds the lock")
            return 0
        with acting_principal.autonomous():
            async with task_session() as session:
                reminded = await sweep(session)
    if reminded:
        logger.info("Request reminder sweep: %d requests", reminded)
    return reminded


@worker_ready.connect
def _ensure_partitions_at_start(**_kwargs) -> None:
    """Run the partition check once when a worker starts (the beat entry first fires a day later).

    Not in the isolated media worker, which has no database.
    """
    if MEDIA_WORKER:
        return
    try:
        run_async(_ensure_partitions_async())
        logger.info("Conversation partitions checked at worker start")
    except Exception as exc:  # noqa: BLE001 - a start-up check must not stop the worker
        logger.warning("Conversation partition check at worker start failed: %s", describe_error(exc))
