"""The backfill of ``security_audit_logs.issue_ids`` for rows written before the column (migration 0155).

``backfill_audit_issue_ids`` runs one slice of the job
(``specivo.services.audit_issue_ids_backfill``) under a Redis lock and queues
the next slice until the job has finished. Nobody starts it by hand: the
audit partition check queues it (at worker start and daily) while the job
has not finished, so a chain whose message was lost starts again. A failed
slice is retried with a growing delay, :data:`MAX_ERRORS` times in a row at
most; the job's cursor keeps what was done.
"""

from __future__ import annotations

import logging

from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_LOCK_KEY = "specivo:backfill_audit_issue_ids"
#: Above a slice (``audit_issue_ids_backfill.SLICE_SECONDS``), so the lock outlives no live run by long.
_LOCK_TIMEOUT = 600  # seconds

#: The next slice waits this long, so other work gets the worker in between.
NEXT_SLICE_SECONDS = 2
#: After a failed slice, retry this much later, times the attempt.
ERROR_RETRY_SECONDS = 60
#: Failed slices in a row before the chain stops (the daily partition check queues a new one).
MAX_ERRORS = 5


@celery_app.task(bind=True, ignore_result=True)
def backfill_audit_issue_ids(self, errors: int = 0) -> None:
    """Fill ``issue_ids`` of older audit rows for one slice of time, then queue the next slice."""
    try:
        outcome = run_async(backfill_slice(self.request.id))
    except Exception as exc:
        logger.error("Audit issue ids backfill slice failed (%s)", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        outcome = "error"
    queue_next_slice(outcome, errors)


async def backfill_slice(task_id: str | None = None) -> str:
    """One slice under the run lock: ``finished``, ``continue``, ``current`` or ``busy`` (another run holds it)."""
    from specivo.services.audit_issue_ids_backfill import run_slice
    from specivo.tasks._async import task_session

    async with beat_lock(_LOCK_KEY, _LOCK_TIMEOUT) as acquired:
        if not acquired:
            return "busy"
        async with task_session() as session:
            return await run_slice(session, task_id=task_id)


def queue_next_slice(outcome: str, errors: int) -> bool:
    """Queue the chain's next slice for *outcome* of this one; never raises. True when one was queued."""
    if outcome == "continue":
        kwargs: dict[str, object] = {"countdown": NEXT_SLICE_SECONDS}
    elif outcome == "error" and errors + 1 < MAX_ERRORS:
        kwargs = {"countdown": ERROR_RETRY_SECONDS * (errors + 1), "kwargs": {"errors": errors + 1}}
    else:
        return False  # finished, current, busy (a chain runs), or too many errors in a row
    try:
        backfill_audit_issue_ids.apply_async(retry=False, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the daily partition check queues the chain again
        logger.warning("Could not queue the next audit issue ids slice (%s)", type(exc).__name__)
        return False
    return True


async def queue_if_unfinished() -> bool:
    """Start the chain when the job has not finished (the audit partition check); never raises."""
    from specivo.services.audit_issue_ids_backfill import is_finished
    from specivo.tasks._async import task_session

    try:
        async with task_session() as session:
            if await is_finished(session):
                return False
        backfill_audit_issue_ids.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - the next check tries again
        logger.warning("Could not queue the audit issue ids backfill (%s)", type(exc).__name__)
        return False
    return True
