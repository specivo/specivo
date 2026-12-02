"""Celery task for throttled audit rows: write the counts of keys that stopped.

The work itself lives in :func:`specivo.services.audit_throttle.sweep`.
"""

from __future__ import annotations

import logging

from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


@celery_app.task(ignore_result=True)
def sweep_audit_throttle() -> int:
    """Write one summary row per throttled audit key whose window closed with events left out."""
    from specivo.services.audit_throttle import sweep

    async def _run() -> int:
        async with task_session() as session:
            return await sweep(session)

    written: int = run_async(_run())
    if written:
        logger.info("Audit throttle sweep wrote %d summary row(s)", written)
    return written
