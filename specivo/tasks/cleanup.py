"""Periodic cleanup tasks for expired tokens and stale data.

Tasks:
- cleanup_expired_tokens: Delete expired password reset tokens and refresh tokens,
  and incoming repository and outgoing webhook deliveries past their retention period,
  and Hermes delivery ids older than seven days.
- ensure_audit_partitions: Keep the audit log's monthly partitions and drop those past retention,
  and queue the ``issue_ids`` backfill while it has not finished (``specivo.tasks.audit_issue_ids``).
- drop_partition_exclusions: every 15 minutes, drop the ``ck_attach_*``
  constraints a failed or stopped partition run left on a default partition
  (they refuse writes of their month until they go;
  ``specivo.core.partitioning.drop_leftover_exclusions``), then attach the
  current month or months waiting in a default when any is missing.
  For conversation kinds in use, and the ingest batches of a chat source,
  also next month's; for every kind the list levels its first conversation
  needs (``partition_management.catch_up_group``).
- purge_wiki_trash: Delete wiki pages that have been in the trash longer than
  ``WIKI_TRASH_RETENTION_DAYS``, with their attachments and files.
- purge_old_notifications: Delete read or done notifications older than
  ``NOTIFICATION_RETENTION_DAYS`` and unread ones older than twice that.
- purge_agent_work_activities: Delete agent work activity older than
  ``AGENT_ACTIVITY_RETENTION_DAYS`` (see ``specivo.services.agent_activity_retention``).
- purge_credential_audit_logs: Delete credential audit rows older than
  ``CREDENTIAL_AUDIT_RETENTION_MONTHS`` (see ``specivo.services.credential_audit_retention``).
- purge_search_impressions: Delete search impressions older than
  ``SEARCH_IMPRESSION_RETENTION_DAYS`` (see ``specivo.services.search_impression_retention``).
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

from celery.signals import worker_ready

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import MEDIA_WORKER, celery_app
from specivo.tasks._async import run_async

if TYPE_CHECKING:
    from specivo.services.attachment_file_sweep import FileSweepResult

logger = logging.getLogger(__name__)

_LOCK_KEY = "specivo:cleanup_expired_tokens"
_LOCK_TIMEOUT = 120  # seconds — max time the lock is held

_WIKI_TRASH_LOCK_KEY = "specivo:purge_wiki_trash"
_WIKI_TRASH_LOCK_TIMEOUT = 600  # seconds

_NOTIFICATION_PURGE_LOCK_KEY = "specivo:purge_old_notifications"
_NOTIFICATION_PURGE_LOCK_TIMEOUT = 600  # seconds

_ACTIVITY_PURGE_LOCK_KEY = "specivo:purge_agent_work_activities"
# Above the purge's own time budget (``agent_activity_retention.PURGE_TIME_BUDGET_SECONDS``).
_ACTIVITY_PURGE_LOCK_TIMEOUT = 900  # seconds

_CREDENTIAL_AUDIT_PURGE_LOCK_KEY = "specivo:purge_credential_audit_logs"
# Above the purge's own time budget (``credential_audit_retention.PURGE_TIME_BUDGET_SECONDS``).
_CREDENTIAL_AUDIT_PURGE_LOCK_TIMEOUT = 900  # seconds

_IMPRESSION_PURGE_LOCK_KEY = "specivo:purge_search_impressions"
# Above the purge's own time budget (``search_impression_retention.PURGE_TIME_BUDGET_SECONDS``).
_IMPRESSION_PURGE_LOCK_TIMEOUT = 900  # seconds

_ATTACHMENT_SWEEP_LOCK_KEY = "specivo:sweep-orphan-attachments"
_ATTACHMENT_SWEEP_LOCK_TIMEOUT = 1800  # seconds
_ATTACHMENT_FILE_GRACE = timedelta(days=1)


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def sweep_orphan_attachments(self) -> None:
    """Clean up attachment rows and files left behind by deletes or failed uploads."""
    try:
        run_async(_sweep_orphan_attachments_async())
    except Exception as exc:
        logger.warning("Attachment orphan sweep failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _sweep_orphan_attachments_async() -> None:
    from specivo.core.utils import utcnow
    from specivo.services.attachment_cleanup import remove_orphan_attachment_rows
    from specivo.services.attachment_file_sweep import sweep_unreferenced_attachment_files
    from specivo.tasks._async import task_session

    async with beat_lock(_ATTACHMENT_SWEEP_LOCK_KEY, _ATTACHMENT_SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            return
        async with task_session() as session:
            rows = await remove_orphan_attachment_rows(session)
            await session.commit()
        async with task_session() as session:
            files = await sweep_unreferenced_attachment_files(session, utcnow() - _ATTACHMENT_FILE_GRACE)
        _log_attachment_sweep(rows, files)


def _log_attachment_sweep(rows: int, files: FileSweepResult) -> None:
    """One summary line; each file and any brake were logged by the sweep itself."""
    if files.mode == "dry_run" and files.candidates:
        logger.info(
            "Attachment orphan sweep: removed %d rows; dry run, %d unreferenced files would move to the trash",
            rows,
            files.candidate_count,
        )
    elif rows or files.removed or files.purged:
        logger.info(
            "Attachment orphan sweep: removed %d rows, moved %d unreferenced files to the trash, purged %d older ones",
            rows,
            files.removed,
            files.purged,
        )


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def cleanup_expired_tokens(self) -> None:
    """Delete expired password reset tokens and refresh tokens.

    Uses a Redis lock to prevent concurrent runs across multiple workers.
    """
    try:
        run_async(_cleanup_async())
    except Exception as exc:
        logger.warning("Token cleanup failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _cleanup_async() -> None:
    """Async implementation of token cleanup with Redis distributed lock."""
    from sqlalchemy import delete

    from specivo.core.utils import utcnow
    from specivo.models.auth import PasswordResetToken, RefreshToken
    from specivo.tasks._async import task_session

    async with beat_lock(_LOCK_KEY, _LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Token cleanup skipped — another worker holds the lock")
            return
        # The webhook purge's time budget counts from here, so the whole run stays inside the lock.
        locked_at = time.monotonic()
        now = utcnow()
        async with task_session() as session:
            # Delete expired password reset tokens
            reset_stmt = delete(PasswordResetToken).where(PasswordResetToken.expires_at < now)
            reset_result = await session.execute(reset_stmt)
            reset_count = reset_result.rowcount

            # Delete used password reset tokens older than 7 days
            from datetime import timedelta

            used_cutoff = now - timedelta(days=7)
            used_stmt = delete(PasswordResetToken).where(
                PasswordResetToken.used_at.is_not(None),
                PasswordResetToken.used_at < used_cutoff,
            )
            used_result = await session.execute(used_stmt)
            used_count = used_result.rowcount

            # Email change links, a week after they expired (used or not)
            from specivo.models.auth import EmailChangeToken

            await session.execute(delete(EmailChangeToken).where(EmailChangeToken.expires_at < now - timedelta(days=7)))

            # Delete expired refresh tokens
            refresh_stmt = delete(RefreshToken).where(RefreshToken.expires_at < now)
            refresh_result = await session.execute(refresh_stmt)
            refresh_count = refresh_result.rowcount

            # Repository webhook delivery log, kept for 30 days
            from specivo.services.repository_hooks import purge_old_deliveries

            delivery_count = await purge_old_deliveries(session)

            # Hermes delivery ids, kept seven days for the redelivery check
            from specivo.services.hermes_event_service import purge_old_deliveries as purge_hermes_deliveries

            hermes_count = await purge_hermes_deliveries(session)

            await session.commit()

            if hermes_count:
                logger.info("Hermes delivery cleanup: deleted %d old delivery ids", hermes_count)

            if delivery_count:
                logger.info("Repository delivery cleanup: deleted %d old deliveries", delivery_count)

            total = reset_count + used_count + refresh_count
            if total > 0:
                logger.info(
                    "Token cleanup: deleted %d expired reset, %d used reset, %d expired refresh tokens",
                    reset_count,
                    used_count,
                    refresh_count,
                )

        # Outgoing webhook delivery log: settled rows only, committed batch by batch
        from specivo.services.webhook_delivery import purge_old_deliveries as purge_old_webhook_deliveries

        async with task_session() as session:
            webhook_count = await purge_old_webhook_deliveries(session, started=locked_at)

        if webhook_count:
            logger.info("Webhook delivery cleanup: deleted %d old deliveries", webhook_count)


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def ensure_audit_partitions(self) -> None:
    """Create the audit log's monthly partitions 3 months ahead and drop those past retention.

    Retention is ``AUDIT_LOG_RETENTION_MONTHS`` (default 12, ``0`` keeps everything).
    """
    try:
        run_async(_ensure_audit_partitions_async())
    except Exception as exc:
        logger.warning("Audit partition maintenance failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _ensure_audit_partitions_async() -> None:
    from specivo.core.config import get_settings
    from specivo.services import audit_retention
    from specivo.tasks._async import task_session
    from specivo.tasks.partition_management import ensure_ai_usage_partitions

    async with task_session() as session:
        # Retention records the audit partition changes and any failures.
        await audit_retention.run(session, get_settings().audit_log_retention_months)
        await ensure_ai_usage_partitions(session)
        await session.commit()
    # Rows written before ``issue_ids`` existed: their backfill runs until it has finished.
    from specivo.tasks.audit_issue_ids import queue_if_unfinished

    await queue_if_unfinished()


@celery_app.task(bind=True, max_retries=0)
def drop_partition_exclusions(self) -> None:  # noqa: ARG001
    """Drop the attach constraints a failed partition run left; see the module docstring."""
    try:
        dropped = run_async(_drop_partition_exclusions_async())
    except Exception as exc:  # noqa: BLE001 - the next run tries again
        logger.warning("Partition constraint clean-up failed: %s", describe_error(exc))
        return
    if dropped:
        logger.warning("Dropped partition attach constraints left by a failed run: %s", dropped)


async def _drop_partition_exclusions_async() -> list[tuple[str, str]]:
    from specivo.conversations.api import partition_kinds_in_use
    from specivo.core.partitioning import drop_leftover_exclusions
    from specivo.tasks._async import task_session
    from specivo.tasks.partition_management import catch_up_group, registry

    dropped: list[tuple[str, str]] = []
    async with task_session() as session:
        used = set(await partition_kinds_in_use(session))
        for group in registry():
            dropped += await drop_leftover_exclusions(session, group)
            await session.commit()  # each group's lock and drops end here
            created = await catch_up_group(session, group, used)
            await session.commit()
            if created:
                logger.info("Partitions created by the periodic catch-up: %s", created)
    return dropped


@worker_ready.connect
def _ensure_audit_partitions_at_start(**_kwargs) -> None:
    """Run the partition check once when a worker starts.

    The beat entry first fires a day after start; without this a fresh
    install would write its first audit rows into the default partition.
    Not in the isolated media worker, which has no database.
    """
    if MEDIA_WORKER:
        return
    try:
        run_async(_ensure_audit_partitions_async())
        logger.info("Audit log partitions checked at worker start")
    except Exception as exc:  # noqa: BLE001 - a start-up check must not stop the worker
        logger.warning("Audit partition check at worker start failed: %s", describe_error(exc))


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def purge_wiki_trash(self) -> None:
    """Delete wiki pages in the trash longer than ``WIKI_TRASH_RETENTION_DAYS`` (default 90, ``0`` keeps them)."""
    try:
        run_async(_purge_wiki_trash_async())
    except Exception as exc:
        logger.warning("Wiki trash purge failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _purge_wiki_trash_async() -> None:
    from specivo.core.config import get_settings
    from specivo.services.wiki_service import WikiService
    from specivo.tasks._async import task_session

    retention_days = get_settings().wiki_trash_retention_days
    if retention_days == 0:
        return

    async with beat_lock(_WIKI_TRASH_LOCK_KEY, _WIKI_TRASH_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Wiki trash purge skipped — another worker holds the lock")
            return
        async with task_session() as session:
            purge = await WikiService().hard_delete_expired_pages(session, retention_days=retention_days)
            await session.commit()

        # Files only go once the rows are committed (best effort: the rows are gone).
        for path in purge.files:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not delete attachment file %s: %s", path, exc)

        if purge.page_ids:
            logger.info(
                "Wiki trash purge: deleted %d pages and %d attachments older than %d days",
                len(purge.page_ids),
                len(purge.files),
                retention_days,
            )


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def purge_old_notifications(self) -> None:
    """Delete notifications past ``NOTIFICATION_RETENTION_DAYS`` (default 90; unread: twice that; ``0`` keeps them)."""
    try:
        run_async(_purge_old_notifications_async())
    except Exception as exc:
        logger.warning("Notification purge failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _purge_old_notifications_async() -> int:
    from specivo.core.config import get_settings
    from specivo.services.notification_store import purge_old_notifications as purge
    from specivo.tasks._async import task_session

    retention_days = get_settings().notification_retention_days
    if retention_days == 0:
        return 0

    async with beat_lock(_NOTIFICATION_PURGE_LOCK_KEY, _NOTIFICATION_PURGE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Notification purge skipped — another worker holds the lock")
            return 0
        async with task_session() as session:
            count = await purge(session, retention_days)
        if count:
            logger.info("Notification purge: deleted %d notifications older than their retention", count)
        return count


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def purge_agent_work_activities(self) -> None:
    """Delete agent work activity past ``AGENT_ACTIVITY_RETENTION_DAYS`` (default 400, ``0`` keeps it)."""
    try:
        run_async(_purge_agent_work_activities_async())
    except Exception as exc:
        logger.warning("Agent activity purge failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _purge_agent_work_activities_async() -> int:
    from specivo.core.config import get_settings
    from specivo.services.agent_activity_retention import purge_expired_activities
    from specivo.tasks._async import task_session

    retention_days = get_settings().agent_activity_retention_days
    if retention_days == 0:
        return 0

    async with beat_lock(_ACTIVITY_PURGE_LOCK_KEY, _ACTIVITY_PURGE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Agent activity purge skipped — another worker holds the lock")
            return 0
        async with task_session() as session:
            count = await purge_expired_activities(session, retention_days)
        if count:
            logger.info("Agent activity purge: deleted %d rows older than %d days", count, retention_days)
        return count


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def purge_credential_audit_logs(self) -> None:
    """Delete credential audit rows past ``CREDENTIAL_AUDIT_RETENTION_MONTHS`` (default 24, ``0`` keeps them)."""
    try:
        run_async(_purge_credential_audit_logs_async())
    except Exception as exc:
        logger.warning("Credential audit purge failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _purge_credential_audit_logs_async() -> int:
    from specivo.core.config import get_settings
    from specivo.services.credential_audit_retention import purge_expired_credential_audit
    from specivo.tasks._async import task_session

    months = get_settings().credential_audit_retention_months
    if months == 0:
        return 0

    async with beat_lock(_CREDENTIAL_AUDIT_PURGE_LOCK_KEY, _CREDENTIAL_AUDIT_PURGE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Credential audit purge skipped — another worker holds the lock")
            return 0
        async with task_session() as session:
            count = await purge_expired_credential_audit(session, months)
        if count:
            logger.info("Credential audit purge: deleted %d rows older than %d months", count, months)
        return count


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def purge_search_impressions(self) -> None:
    """Delete search impressions past ``SEARCH_IMPRESSION_RETENTION_DAYS`` (default 90)."""
    try:
        run_async(_purge_search_impressions_async())
    except Exception as exc:
        logger.warning("Search impression purge failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _purge_search_impressions_async() -> int:
    from specivo.core.config import get_settings
    from specivo.services.search_impression_retention import purge_expired_impressions
    from specivo.tasks._async import task_session

    retention_days = get_settings().search_impression_retention_days
    async with beat_lock(_IMPRESSION_PURGE_LOCK_KEY, _IMPRESSION_PURGE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Search impression purge skipped — another worker holds the lock")
            return 0
        async with task_session() as session:
            count = await purge_expired_impressions(session, retention_days)
        if count:
            logger.info("Search impression purge: deleted %d rows older than %d days", count, retention_days)
        return count
