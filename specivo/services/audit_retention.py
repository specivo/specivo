"""The audit trail of the audit log's own retention: each month dropped, old rows deleted, repeated failures.

:func:`run` is the daily job (``specivo.tasks.cleanup``): it creates the months ahead,
drops whole months of security audit rows older than the retention
(``specivo.tasks.partition_management.prune_partitions``) and writes, as the
system (no user, no request):

- ``audit_partition_dropped`` for each monthly table dropped: its name, its
  bounds, its rows by the planner's estimate (counting would read the month),
  the retention in months and the cutoff;
- ``audit_rows_pruned`` when old rows were deleted from the default partition:
  how many, and the cutoff;
- ``audit_retention_failed`` when a month could not be dropped, the default
  partition's delete failed, or the whole run failed (target ``run``): what
  failed (the error's class and SQLSTATE, never its text) and ``failed_days``,
  the days in a row (UTC) with a failed run;
- ``audit_retention_recovered`` on the first run that fails nothing after
  failed ones (retention turned off counts as such a run), with the count it ends.

The job also runs at every worker start and on its retries, so a day with
several failed runs counts once. The streak is read from the newest of the
last two kinds (:func:`failure_streak`), without a row per successful day.
After :data:`WARN_AFTER` failed days in a row the admin dashboard warns.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.utils import utcnow
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.tasks import partition_management as pm

logger = logging.getLogger(__name__)

#: Days in a row with a failed run before the admin dashboard warns.
WARN_AFTER = 3

_STREAK_EVENTS = (AuditEvent.AUDIT_RETENTION_FAILED.value, AuditEvent.AUDIT_RETENTION_RECOVERED.value)


async def run(session: AsyncSession, months: int) -> None:
    """Create the months ahead, apply the retention and record what it did; a crash is recorded, then raised."""
    try:
        await pm.ensure_partitions(session)
        await session.commit()
        # Retention runs in autocommit on a connection of its own (no lock outlives its statement).
        engine = session.bind
        if not isinstance(engine, AsyncEngine):
            raise TypeError("the session is bound to an engine")
        result = await pm.prune_partitions(engine, months)
    except Exception as exc:
        await session.rollback()
        await _record_crash(session, pm.RetentionResult(failures=[pm.failure_of("run", exc)]), months)
        raise
    await record(session, result, months)
    await session.commit()


async def _record_crash(session: AsyncSession, result: pm.RetentionResult, months: int) -> None:
    try:
        await record(session, result, months)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - the run's own error, raised next, is the one that matters
        await session.rollback()
        logger.warning("Could not record the failed audit retention run: %s", type(exc).__name__)


async def _newest(session: AsyncSession) -> tuple[str, dict[str, Any], date] | None:
    """The newest failure or recovery row: its type, details and day (UTC)."""
    row = (
        await session.execute(
            select(SecurityAuditLog.event_type, SecurityAuditLog.details, SecurityAuditLog.created_at)
            .where(SecurityAuditLog.event_type.in_(_STREAK_EVENTS))
            .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return row.event_type, row.details or {}, row.created_at.date()


def _days(newest: tuple[str, dict[str, Any], date] | None) -> int:
    if newest is None or newest[0] != AuditEvent.AUDIT_RETENTION_FAILED.value:
        return 0
    count = newest[1].get("failed_days")
    return count if isinstance(count, int) and count > 0 else 1


async def failure_streak(session: AsyncSession) -> int:
    """Days in a row with a failed retention run, as the newest failure or recovery row says (0: none)."""
    return _days(await _newest(session))


async def record(session: AsyncSession, result: pm.RetentionResult, months: int, *, today: date | None = None) -> None:
    """Write the audit rows of one retention run (see the module docstring). The caller commits."""
    if result.skipped:
        return
    # Serialises with other runs (worker start, beat, retries) until the caller commits: one streak count.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
        {"namespace": pm.ADVISORY_NAMESPACE, "key": pm.AUDIT_LOG.key},
    )
    audit = SecurityAuditService()
    cutoff = result.cutoff.isoformat() if result.cutoff is not None else None
    for month in result.dropped:
        details: dict[str, Any] = {
            "partition": month.name,
            "bounds": month.bounds,
            "rows_estimate": month.rows_estimate,
            "retention_months": months,
            "cutoff": cutoff,
        }
        await audit.log_event(session, AuditEvent.AUDIT_PARTITION_DROPPED, details=details)
    if result.default_deleted:
        details = {"partition": pm.DEFAULT_PARTITION, "rows": result.default_deleted, "cutoff": cutoff}
        await audit.log_event(session, AuditEvent.AUDIT_ROWS_PRUNED, details=details)
    await _record_outcome(session, audit, result, months, today or utcnow().date())


async def _record_outcome(
    session: AsyncSession, audit: SecurityAuditService, result: pm.RetentionResult, months: int, today: date
) -> None:
    newest = await _newest(session)
    previous = _days(newest)
    if result.failures:
        # A second failed run on the same day keeps the count.
        same_day = previous and newest is not None and newest[2] >= today
        details = {
            "failures": [{"target": f.target, "error": f.error, "sqlstate": f.sqlstate} for f in result.failures],
            "failed_days": previous if same_day else previous + 1,
            "retention_months": months,
            "cutoff": result.cutoff.isoformat() if result.cutoff else None,
        }
        await audit.log_event(session, AuditEvent.AUDIT_RETENTION_FAILED, details=details)
    elif previous:
        await audit.log_event(session, AuditEvent.AUDIT_RETENTION_RECOVERED, details={"failed_days": previous})
