"""Retention of search impressions: the cutoff and the daily purge.

``SEARCH_IMPRESSION_RETENTION_DAYS`` (default 90, at least 1) bounds
``search_impressions``: a row whose ``occurred_at`` is before the cutoff (now
minus that many days) is deleted by the daily purge, oldest first, in committed
batches within a time budget (the next run goes on). There is no "keep
forever": impressions are personal data. The query texts they point to are in
the audit log, under its own (longer) retention.

Why not monthly partitions, as the design page suggested: with a retention of
weeks the table stays small, and a batched delete on the ``occurred_at`` index
(the shape of the agent activity purge) needs no third partition family to
create, attach and drop.

Each run that deleted rows writes one ``search_impressions_purged`` audit row
(no user): the cutoff, the retention, how many rows, and whether it stopped early.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import Delete, any_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.search_impression import SearchImpression
from specivo.services.batched_delete import BatchedDelete, delete_and_record
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

#: Rows per purge transaction.
PURGE_BATCH = 5000
#: Seconds one purge run may spend before it leaves the rest to the next run.
PURGE_TIME_BUDGET_SECONDS = 600
#: Batches one run never goes past, whatever the time.
PURGE_MAX_BATCHES = 5000


def impression_cutoff(retention_days: int, *, now: datetime | None = None) -> datetime:
    """The oldest instant still kept."""
    return (now or utcnow()) - timedelta(days=retention_days)


def purge_batch_statement(cutoff: datetime, batch_size: int) -> Delete:
    """Delete at most *batch_size* rows older than *cutoff*, oldest first (by the ``occurred_at`` index)."""
    batch = (
        select(SearchImpression.id)
        .where(SearchImpression.occurred_at < cutoff)
        .order_by(SearchImpression.occurred_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    return delete(SearchImpression).where(SearchImpression.id == any_(func.array(batch.scalar_subquery())))


async def purge_expired_impressions(
    session: AsyncSession,
    retention_days: int,
    *,
    batch_size: int = PURGE_BATCH,
    time_budget: float = PURGE_TIME_BUDGET_SECONDS,
    max_batches: int = PURGE_MAX_BATCHES,
    now: datetime | None = None,
) -> int:
    """Delete the impressions past *retention_days*, batch by batch; returns how many."""
    cutoff = impression_cutoff(retention_days, now=now)

    async def record(run: BatchedDelete) -> None:
        await SecurityAuditService().log_event(
            session,
            AuditEvent.SEARCH_IMPRESSIONS_PURGED,
            user_id=None,
            resource_type="search_impression",
            details={
                "cutoff": cutoff.isoformat(),
                "retention_days": retention_days,
                "deleted": run.deleted,
                "stopped_early": run.stopped_early,
            },
        )
        await session.commit()

    run = await delete_and_record(
        session,
        purge_batch_statement(cutoff, batch_size),
        record,
        batch_size=batch_size,
        time_budget=time_budget,
        max_batches=max_batches,
    )
    if run.stopped_early:
        logger.info("Search impression purge: stopped after %d batches; the next run goes on", run.batches)
    return run.deleted
