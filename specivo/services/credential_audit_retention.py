"""Retention of the credential audit trail (``credential_audit_logs``): the cutoff and the daily purge.

Every credential the broker issues to an agent for an external system
(GitHub, GitLab), and every revocation, writes a row. Nothing removed them, so the table
grew for as long as the instance ran. ``CREDENTIAL_AUDIT_RETENTION_MONTHS``
(default 24, ``0`` keeps everything) bounds it the way
``AUDIT_LOG_RETENTION_MONTHS`` bounds the security audit log: whole calendar
months are kept, counted in UTC. The cutoff is the first day of the current
month minus that many months; with 24, everything before the same month two
years ago goes. The shortest retention, 1, still keeps the current month and
the whole month before it (at least 28 days).

The purge deletes the oldest rows first, in committed batches, through
``ix_credential_audit_logs_created_at`` (:mod:`specivo.services.batched_delete`),
and writes one ``credential_audit_purged`` security audit row (no user; the
cutoff, the retention and how many rows) per run that deleted any. Issued
credentials themselves are not touched: only their audit trail ages out.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

from sqlalchemy import Delete, any_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.credential import CredentialAuditLog
from specivo.services.batched_delete import BatchedDelete, delete_and_record
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

#: Rows per purge transaction.
PURGE_BATCH = 2000
#: Seconds one purge run may spend before it leaves the rest to the next run.
PURGE_TIME_BUDGET_SECONDS = 600
#: Batches one run never goes past, whatever the time.
PURGE_MAX_BATCHES = 5000


def credential_audit_cutoff(retention_months: int | None = None, *, today: date | None = None) -> datetime | None:
    """The first moment still kept (midnight UTC, the first of a month); ``None`` when everything is kept.

    *retention_months* defaults to ``CREDENTIAL_AUDIT_RETENTION_MONTHS``.
    """
    months = get_settings().credential_audit_retention_months if retention_months is None else retention_months
    if months <= 0:
        return None
    day = today or utcnow().date()
    index = day.year * 12 + day.month - 1 - months
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)


def purge_batch_statement(cutoff: datetime, batch_size: int) -> Delete:
    """Delete at most *batch_size* rows written before *cutoff*, the oldest first.

    The shape of the agent activity purge: the batch's ids are fetched first
    (an InitPlan reading ``ix_credential_audit_logs_created_at`` in order, so a
    generic plan never prefers a scan of the table for the ``LIMIT``) and
    deleted by ``id = ANY(array)``.
    """
    batch = (
        select(CredentialAuditLog.id)
        .where(CredentialAuditLog.created_at < cutoff)
        .order_by(CredentialAuditLog.created_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
    )
    return delete(CredentialAuditLog).where(CredentialAuditLog.id == any_(func.array(batch.scalar_subquery())))


async def purge_expired_credential_audit(
    session: AsyncSession,
    retention_months: int,
    *,
    today: date | None = None,
    batch_size: int = PURGE_BATCH,
    time_budget: float = PURGE_TIME_BUDGET_SECONDS,
    max_batches: int = PURGE_MAX_BATCHES,
) -> int:
    """Delete the credential audit rows past *retention_months*, batch by batch; returns how many.

    Each batch is committed on its own. ``0`` keeps everything. A run stops
    when nothing is left, or when its time budget or batch cap is spent (the
    next run goes on).
    """
    cutoff = credential_audit_cutoff(retention_months, today=today)
    if cutoff is None:
        return 0

    async def record(run: BatchedDelete) -> None:
        await _audit(session, cutoff, retention_months, run)

    run = await delete_and_record(
        session,
        purge_batch_statement(cutoff, batch_size),
        record,
        batch_size=batch_size,
        time_budget=time_budget,
        max_batches=max_batches,
    )
    if run.stopped_early:
        logger.info("Credential audit purge: stopped after %d batches; the next run goes on", run.batches)
    return run.deleted


async def _audit(session: AsyncSession, cutoff: datetime, retention_months: int, run: BatchedDelete) -> None:
    """One ``credential_audit_purged`` system row for a run that deleted rows, committed."""
    await SecurityAuditService().log_event(
        session,
        AuditEvent.CREDENTIAL_AUDIT_PURGED,
        user_id=None,
        resource_type="credential_audit_log",
        details={
            "cutoff": cutoff.date().isoformat(),
            "retention_months": retention_months,
            "deleted": run.deleted,
            "stopped_early": run.stopped_early,
        },
    )
    await session.commit()
