"""Celery task for throttled audit rows: write the counts of keys that stopped.

The work itself lives in :func:`specivo.services.audit_throttle_sweep.sweep`.
"""

from __future__ import annotations

import logging

from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


#: A sweep that hangs (Valkey or the database not answering) is stopped before the next one is due.
SOFT_TIME_LIMIT_SECONDS = 90
TIME_LIMIT_SECONDS = 110


@celery_app.task(ignore_result=True, soft_time_limit=SOFT_TIME_LIMIT_SECONDS, time_limit=TIME_LIMIT_SECONDS)
def sweep_audit_throttle() -> int:
    """Write one summary row per throttled audit key whose window closed with events left out."""
    from specivo.services.audit_throttle_sweep import sweep

    async def _run() -> int:
        async with task_session() as session:
            return await sweep(session)

    written: int = run_async(_run())
    if written:
        logger.info("Audit throttle sweep wrote %d summary row(s)", written)
    return written
