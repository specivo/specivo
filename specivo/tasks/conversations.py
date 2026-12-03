"""Conversation tasks.

- sweep_conversation_orphans: nightly, run the conversations orphan sweep
  (``conversations.api.sweep_orphans``) and write what it found as audit
  events: ``conversation_orphan_found`` for a conversation whose project or
  owner is gone and for a member row of a deleted user (reported only),
  ``conversation_access_repaired`` for a meeting conversation whose access or
  members had drifted from the meeting's (repaired in the same transaction).
  Details hold ids and the finding, never text.
"""

from __future__ import annotations

import logging

from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_conversation_orphans"
_SWEEP_LOCK_TIMEOUT = 1800  # seconds


@celery_app.task(bind=True, max_retries=1, default_retry_delay=300)
def sweep_conversation_orphans(self) -> None:
    """Report conversation orphans and repair drifted meeting access; see the module docstring."""
    try:
        run_async(_sweep_async())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Conversation orphan sweep failed: %s", type(exc).__name__)
        raise self.retry(exc=exc)  # noqa: B904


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
