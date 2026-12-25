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
3. rows past the log retention whose file is gone are deleted.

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

from sqlalchemy import Delete, any_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.task_limits import soft_limit_reached
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import InboundMessage
from specivo.services.batched_delete import delete_in_batches
from specivo.services.inbound_mail import storage

logger = logging.getLogger(__name__)

#: Rows per purge transaction.
PURGE_BATCH = 500
#: Seconds one purge run may spend before it leaves the rest to the next run.
PURGE_TIME_BUDGET_SECONDS = 600
#: Batches one run never goes past, whatever the time.
PURGE_MAX_BATCHES = 2000
#: Temporary files older than this are left over from a killed write.
PARTIAL_MAX_AGE_SECONDS = 86400


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """What one purge run removed."""

    raw_files: int
    orphan_files: int
    rows: int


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
        gone = await asyncio.to_thread(_delete_files, [str(path) for _id, path in rows])
        # Only rows whose file is gone lose their path; the others are tried again next run.
        ids = [row_id for row_id, path in rows if str(path) in gone]
        if not ids:
            await session.rollback()
            break
        await session.execute(
            update(InboundMessage)
            .where(InboundMessage.id.in_(ids))
            .values(raw_path=None)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
        cleared += len(ids)
        if len(rows) < PURGE_BATCH or time.monotonic() >= deadline or soft_limit_reached():
            break
    return cleared


def _delete_files(names: list[str]) -> set[str]:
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


def _rows_statement(cutoff: datetime) -> Delete:
    batch = (
        select(InboundMessage.id)
        .where(InboundMessage.received_at < cutoff, InboundMessage.raw_path.is_(None))
        .order_by(InboundMessage.received_at)
        .limit(PURGE_BATCH)
        .with_for_update(skip_locked=True)
    )
    return delete(InboundMessage).where(InboundMessage.id == any_(func.array(batch.scalar_subquery())))


async def purge_inbound_mail(session: AsyncSession, *, now: datetime | None = None) -> PurgeResult:
    """One purge run: raw files, then orphan files, then rows. Commits per batch."""
    settings = get_settings()
    now = now or utcnow()
    started = time.monotonic()
    raw_cutoff = _cutoff(settings.mail_in_raw_retention_days, now)
    raw_files = await purge_raw_files(session, raw_cutoff, deadline=started + PURGE_TIME_BUDGET_SECONDS)
    orphan_files = await asyncio.to_thread(purge_orphan_files, raw_cutoff)
    run = await delete_in_batches(
        session,
        _rows_statement(_cutoff(settings.mail_in_log_retention_days, now)),
        batch_size=PURGE_BATCH,
        time_budget=PURGE_TIME_BUDGET_SECONDS,
        max_batches=PURGE_MAX_BATCHES,
        started=started,
    )
    result = PurgeResult(raw_files=raw_files, orphan_files=orphan_files, rows=run.deleted)
    if raw_files or orphan_files or run.deleted:
        logger.info(
            "Inbound mail purge: %d raw file(s), %d orphan file(s), %d row(s)",
            raw_files,
            orphan_files,
            run.deleted,
        )
    return result
