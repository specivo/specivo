"""Retention of inbound mail: raw files after ``MAIL_IN_RAW_RETENTION_DAYS``, rows after ``MAIL_IN_LOG_RETENTION_DAYS``.

Raw mail holds quoted notification text and personal data, so it is kept for
weeks (default 30 days); the log row, which holds no body text, stays much
longer (default 400 days) because it is the dedupe record: a replay of an old
message must still be recognised as a duplicate.

The daily purge, in committed batches within a time budget (the next run goes
on where this one stopped):

1. the raw files of rows past the raw retention are removed first, then the
   rows' ``raw_path`` is cleared, so a failure leaves no file past its time
   (a row pointing at a removed file ends as ``raw_missing`` if processed);
2. files in the storage directory older than the raw retention that no row
   kept (a process killed between writing and committing) are removed, and
   temporary ``.part`` files older than a day;
3. rows past the log retention whose file is gone are deleted; a reply row
   whose reply address may still be valid leaves a tombstone first
   (:mod:`specivo.services.inbound_mail.tombstones`), and tombstones past the
   token lifetime go.

A run that removed anything writes one ``inbound_mail_purged`` audit event
with the counts. Removing a raw file changes its row through one function,
:func:`raw_purged_values`, also used by an administrator's purge of one
source (``sources.admin``): the row's subject, addresses and attachment file
names go with the file.

Runs whether or not incoming mail is switched on: retention applies to what
was stored.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.task_limits import soft_limit_reached
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import FINAL_STATUSES, InboundMessage, InboundStatus
from specivo.services.batched_delete import delete_in_batches
from specivo.services.inbound_mail import storage, tombstones
from specivo.services.inbound_mail.settings import load_mail_in_settings
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

#: Rows per purge transaction.
PURGE_BATCH = 500
#: Seconds one purge run may spend before it leaves the rest to the next run.
PURGE_TIME_BUDGET_SECONDS = 600
#: Batches one run never goes past, whatever the time.
PURGE_MAX_BATCHES = 2000
#: Temporary files older than this are left over from a killed write.
PARTIAL_MAX_AGE_SECONDS = 86400


#: ``details`` keys that may hold attachment file names (the mail's text), dropped with the raw file.
FILENAME_DETAIL_KEYS: tuple[str, ...] = ("skipped_filenames", "filenames")

#: ``details`` with the file names gone: the keys above, and ``filename`` in each skipped attachment.
#: (Migration 0230 runs the same SQL over rows purged before it; keep the two equal.)
DETAILS_WITHOUT_FILENAMES_SQL = (
    "CASE WHEN jsonb_typeof(inbound_messages.details -> 'skipped_attachments') = 'array' "
    "THEN jsonb_set(inbound_messages.details - 'skipped_filenames' - 'filenames', '{skipped_attachments}', "
    "(SELECT coalesce(jsonb_agg(item - 'filename'), '[]'::jsonb) "
    "FROM jsonb_array_elements(inbound_messages.details -> 'skipped_attachments') AS item)) "
    "ELSE inbound_messages.details - 'skipped_filenames' - 'filenames' END"
)
#: ``auth_results`` reduced to its verdicts: no ``authserv-id``, no DKIM or SPF domains.
AUTH_VERDICTS_SQL = (
    "CASE WHEN inbound_messages.auth_results IS NULL THEN NULL ELSE jsonb_build_object("
    "'trusted', inbound_messages.auth_results -> 'trusted', "
    "'dmarc', inbound_messages.auth_results -> 'dmarc', "
    "'dkim', (SELECT coalesce(jsonb_agg(CASE WHEN jsonb_typeof(item) = 'array' THEN item -> 0 ELSE item END), "
    "'[]'::jsonb) FROM jsonb_array_elements(CASE WHEN jsonb_typeof(inbound_messages.auth_results -> 'dkim') = "
    "'array' THEN inbound_messages.auth_results -> 'dkim' ELSE '[]'::jsonb END) AS item), "
    "'spf', CASE WHEN jsonb_typeof(inbound_messages.auth_results -> 'spf') = 'array' "
    "THEN inbound_messages.auth_results -> 'spf' -> 0 ELSE inbound_messages.auth_results -> 'spf' END, "
    "'aligned_pass', inbound_messages.auth_results -> 'aligned_pass') END"
)


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """What one purge run removed."""

    raw_files: int
    orphan_files: int
    rows: int
    tombstones_kept: int = 0
    tombstones_dropped: int = 0
    #: Rows that never had a file (``too_large``, ``unreadable``) cleared once past the raw retention.
    rows_cleared: int = 0

    @property
    def anything(self) -> bool:
        return bool(
            self.raw_files
            or self.orphan_files
            or self.rows
            or self.tombstones_kept
            or self.tombstones_dropped
            or self.rows_cleared
        )


def raw_purged_values() -> dict[str, object]:
    """The column values of a row whose raw file was just removed (the one place that decides them).

    What came from the mail goes with it: the ``Message-ID`` (dedupe reads
    ``message_id_hash``), the subject, the sender's and the recipients'
    addresses and names, attachment file names in ``details``, and the domains
    and server name in ``auth_results`` (its pass/fail verdicts stay). The row
    keeps its timestamps, source, status, reason, class, size, hashes, the
    error class name and the linked user, project, issue and comment.
    """
    return {
        "raw_path": None,
        "message_id": None,
        "auth_results": literal_column(AUTH_VERDICTS_SQL, type_=JSONB),
        "subject": None,
        "from_name": None,
        "from_address": None,
        "envelope_from": None,
        "envelope_to": [],
        "details": literal_column(DETAILS_WITHOUT_FILENAMES_SQL, type_=JSONB),
    }


def _cutoff(days: int, now: datetime) -> datetime:
    return now - timedelta(days=days)


async def purge_raw_files(session: AsyncSession, cutoff: datetime, *, deadline: float) -> int:
    """Remove the raw files of rows received before *cutoff* and clear their ``raw_path``; returns how many rows."""
    cleared = 0
    for _ in range(PURGE_MAX_BATCHES):
        rows = (
            await session.execute(
                select(InboundMessage.id, InboundMessage.raw_path)
                .where(InboundMessage.raw_path.is_not(None), InboundMessage.received_at < cutoff)
                .order_by(InboundMessage.received_at)
                .limit(PURGE_BATCH)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if not rows:
            break
        gone = await asyncio.to_thread(delete_files, [str(path) for _id, path in rows])
        # Only rows whose file is gone lose their path; the others are tried again next run.
        ids = [row_id for row_id, path in rows if str(path) in gone]
        if not ids:
            await session.rollback()
            break
        await session.execute(
            update(InboundMessage)
            .where(InboundMessage.id.in_(ids))
            .values(**raw_purged_values())
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        cleared += len(ids)
        if len(rows) < PURGE_BATCH or time.monotonic() >= deadline or soft_limit_reached():
            break
    return cleared


def delete_files(names: list[str]) -> set[str]:
    """Remove the files *names*; returns the names that are gone now (removed, already missing or not ours)."""
    gone: set[str] = set()
    for name in names:
        try:
            storage.delete_raw(name)
        except storage.RawFileError:
            gone.add(name)  # not a name this storage writes: nothing on disk to keep the path for
        except OSError as exc:
            # The name only, never the content; the row keeps its path and the next run tries again.
            logger.warning("Could not remove raw message file %s (%s)", name, type(exc).__name__)
        else:
            gone.add(name)
    return gone


def _still_old(path: str, oldest: float) -> bool:
    """Whether *path* is still older than *oldest* now: intake may have just reused it (and touched it)."""
    try:
        return os.lstat(path).st_mtime < oldest
    except FileNotFoundError:
        return False


def purge_orphan_files(cutoff: datetime) -> int:
    """Remove stored files older than *cutoff* no row kept, and stale temporary files; returns how many. Blocking.

    Only files whose name this storage writes are touched. A file older than
    the raw retention is past its time whether or not a row names it: a row
    that still does is cleared by :func:`purge_raw_files` first.
    """
    directory = storage.storage_dir()
    oldest = cutoff.timestamp()
    stale_part = time.time() - PARTIAL_MAX_AGE_SECONDS
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return 0
    for entry in entries:
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            mtime = entry.stat(follow_symlinks=False).st_mtime
            if entry.name.endswith(".part") and entry.name.startswith(".") and mtime < stale_part:
                os.unlink(entry.path)
                removed += 1
            elif mtime < oldest and _still_old(entry.path, oldest) and storage.delete_raw(entry.name):
                removed += 1
        except storage.RawFileError:
            continue
        except OSError as exc:
            logger.warning("Could not remove stored mail file %s (%s)", entry.name, type(exc).__name__)
    return removed


async def purge_rows(
    session: AsyncSession, cutoff: datetime, *, ttl_days: int, now: datetime, deadline: float
) -> tuple[int, int]:
    """Delete rows received before *cutoff* whose file is gone, keeping reply tombstones; returns (rows, tombstones)."""
    deleted = kept = 0
    for _ in range(PURGE_MAX_BATCHES):
        ids = list(
            (
                await session.execute(
                    select(InboundMessage.id)
                    .where(InboundMessage.received_at < cutoff, InboundMessage.raw_path.is_(None))
                    .order_by(InboundMessage.received_at)
                    .limit(PURGE_BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        if not ids:
            await session.rollback()
            break
        kept += await tombstones.keep_for(session, ids, ttl_days=ttl_days, now=now)
        await session.execute(
            delete(InboundMessage).where(InboundMessage.id.in_(ids)).execution_options(synchronize_session=False)
        )
        await session.commit()
        deleted += len(ids)
        if len(ids) < PURGE_BATCH or time.monotonic() >= deadline or soft_limit_reached():
            break
    return deleted, kept


def _holds_mail_fields() -> ColumnElement[bool]:
    """A row still holding something from the mail that :func:`raw_purged_values` clears."""
    return or_(
        InboundMessage.message_id.is_not(None),
        InboundMessage.subject.is_not(None),
        InboundMessage.from_address.is_not(None),
        InboundMessage.from_name.is_not(None),
        InboundMessage.envelope_from.is_not(None),
        func.jsonb_array_length(InboundMessage.envelope_to) > 0,
        InboundMessage.auth_results.has_key("authserv_id"),
    )


async def clear_fileless_rows(session: AsyncSession, cutoff: datetime, *, deadline: float) -> int:
    """Clear the mail's fields of finished rows without a file received before *cutoff*; returns how many.

    A message logged from its headers only (over the size cap, or one an IMAP
    source could not read) never had a raw file to purge: its row loses the
    same fields once it is as old as a purged one would be.
    """
    cleared = 0
    final = [status.value for status in FINAL_STATUSES]
    for _ in range(PURGE_MAX_BATCHES):
        ids = list(
            (
                await session.execute(
                    select(InboundMessage.id)
                    .where(
                        InboundMessage.raw_path.is_(None),
                        InboundMessage.received_at < cutoff,
                        or_(
                            InboundMessage.status.in_(final),
                            and_(
                                InboundMessage.status == InboundStatus.FAILED.value,
                                InboundMessage.next_attempt_at.is_(None),
                            ),
                        ),
                        _holds_mail_fields(),
                    )
                    .order_by(InboundMessage.received_at)
                    .limit(PURGE_BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).scalars()
        )
        if not ids:
            await session.rollback()
            break
        await session.execute(
            update(InboundMessage)
            .where(InboundMessage.id.in_(ids))
            .values(**raw_purged_values())
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        cleared += len(ids)
        if len(ids) < PURGE_BATCH or time.monotonic() >= deadline or soft_limit_reached():
            break
    return cleared


async def _drop_tombstones(session: AsyncSession, *, ttl_days: int, now: datetime, started: float) -> int:
    statement = tombstones.expired_statement(ttl_days=ttl_days, now=now, batch_size=PURGE_BATCH)
    if statement is None:
        return 0
    run = await delete_in_batches(
        session,
        statement,
        batch_size=PURGE_BATCH,
        time_budget=PURGE_TIME_BUDGET_SECONDS,
        max_batches=PURGE_MAX_BATCHES,
        started=started,
    )
    return run.deleted


async def _record(session: AsyncSession, result: PurgeResult) -> None:
    settings = get_settings()
    await SecurityAuditService().log_event(
        session,
        AuditEvent.INBOUND_MAIL_PURGED,
        user_id=None,
        resource_type="inbound_message",
        details={
            "raw_files": result.raw_files,
            "orphan_files": result.orphan_files,
            "rows": result.rows,
            "tombstones_kept": result.tombstones_kept,
            "tombstones_dropped": result.tombstones_dropped,
            "rows_cleared": result.rows_cleared,
            "raw_retention_days": settings.mail_in_raw_retention_days,
            "log_retention_days": settings.mail_in_log_retention_days,
        },
    )
    await session.commit()


async def purge_inbound_mail(session: AsyncSession, *, now: datetime | None = None) -> PurgeResult:
    """One purge run: raw files, then orphan files, then rows and tombstones. Commits per batch."""
    settings = get_settings()
    now = now or utcnow()
    started = time.monotonic()
    deadline = started + PURGE_TIME_BUDGET_SECONDS
    ttl_days = (await load_mail_in_settings(session)).reply_token_ttl_days
    await session.commit()
    raw_cutoff = _cutoff(settings.mail_in_raw_retention_days, now)
    raw_files = await purge_raw_files(session, raw_cutoff, deadline=deadline)
    orphan_files = await asyncio.to_thread(purge_orphan_files, raw_cutoff)
    rows_cleared = await clear_fileless_rows(session, raw_cutoff, deadline=deadline)
    rows, kept = await purge_rows(
        session, _cutoff(settings.mail_in_log_retention_days, now), ttl_days=ttl_days, now=now, deadline=deadline
    )
    dropped = await _drop_tombstones(session, ttl_days=ttl_days, now=now, started=started)
    result = PurgeResult(
        raw_files=raw_files,
        orphan_files=orphan_files,
        rows=rows,
        tombstones_kept=kept,
        tombstones_dropped=dropped,
        rows_cleared=rows_cleared,
    )
    if result.anything:
        logger.info(
            "Inbound mail purge: %d raw file(s), %d orphan file(s), %d row(s) deleted, %d cleared, "
            "%d tombstone(s) kept, %d dropped",
            raw_files,
            orphan_files,
            rows,
            rows_cleared,
            kept,
            dropped,
        )
        await _record(session, result)
    return result
