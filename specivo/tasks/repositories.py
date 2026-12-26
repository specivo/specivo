"""Celery tasks for incoming repository webhooks: process one delivery, and sweep up due ones.

The work itself lives in :mod:`specivo.services.repository_hooks`; the
sweeper's claim and the retry rules in
:mod:`specivo.services.repository_delivery_retry`.
"""

from __future__ import annotations

import logging

from specivo.tasks import celery_app
from specivo.tasks._async import run_async, task_session

logger = logging.getLogger(__name__)


@celery_app.task(ignore_result=True)
def process_repository_delivery(delivery_id: int, attempt: int | None = None) -> None:
    """Process one accepted delivery, as the try *attempt* (0 for the first); does nothing for any other state."""
    from specivo.services.repository_hooks import after_commit, process_delivery

    async def _run():
        async with task_session() as session:
            result = await process_delivery(session, delivery_id, attempt)
            await session.commit()
            await after_commit(session, result)

    run_async(_run())


@celery_app.task(ignore_result=True)
def sweep_repository_deliveries() -> int:
    """Claim and queue the accepted deliveries that are due: lost tasks, retries, the next hourly window."""
    from specivo.services.repository_delivery_retry import claim_due
    from specivo.services.repository_hooks import queue_processing

    async def _run():
        async with task_session() as session:
            claimed = await claim_due(session)
            await session.commit()
            return claimed

    due = run_async(_run())
    if due:
        logger.info("Repository delivery sweeper queuing %d delivery(ies)", len(due))
    return queue_processing(due)
