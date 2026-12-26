"""Celery tasks for inbound mail: process one message, sweep up lost ones, and purge old mail.

- ``process_inbound_message``: queued after commit by ``accept()``; runs the
  pipeline for one message (claimed with ``FOR UPDATE SKIP LOCKED``).
- ``sweep_inbound_messages``: every minute (beat), under a ``beat_lock``;
  queues messages whose hand-off was lost, whose retry is due or whose claim
  went stale. Nothing while incoming mail is switched off.
- ``purge_inbound_mail``: daily (beat); raw files past
  ``MAIL_IN_RAW_RETENTION_DAYS``, rows past ``MAIL_IN_LOG_RETENTION_DAYS``.
- ``poll_mail_sources``: every ``MAIL_IN_POLL_INTERVAL_SECONDS`` (beat), under
  a ``beat_lock``; polls each active IMAP source, within a time budget shorter
  than the lock. Nothing while incoming mail is switched off.

The work itself lives in :mod:`specivo.services.inbound_mail`.
"""

from __future__ import annotations

import logging

from specivo.core.config import get_settings
from specivo.core.locks import beat_lock
from specivo.services.inbound_mail.registry import register_core_handlers
from specivo.tasks import MEDIA_WORKER, celery_app
from specivo.tasks._async import run_async, task_session

# Spawned pool children import the tasks without running the parent's worker_init hook.
if not MEDIA_WORKER:
    register_core_handlers()

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_inbound_messages"
_SWEEP_LOCK_TIMEOUT = 120
_PURGE_LOCK_KEY = "specivo:purge_inbound_mail"
_PURGE_LOCK_TIMEOUT = 3600
_POLL_LOCK_KEY = "specivo:poll_mail_sources"
#: A run stops starting sources after this long.
POLL_RUN_SECONDS = 480


def _poll_lock_timeout() -> int:
    """The run, then the longest an IMAP connection outlives it (one command's deadline), and a margin.

    Never shorter than the task's hard time limit, so a stuck run holds the
    lock until the worker kills it and no second run starts beside it.
    """
    run = int(POLL_RUN_SECONDS + get_settings().mail_in_imap_command_seconds + 60)
    return max(run, int(poll_mail_sources.time_limit or 0))


@celery_app.task(ignore_result=True)
def process_inbound_message(message_id: int) -> str | None:
    """Run the pipeline for one message; returns the status it ended in, or None when there was nothing to do."""
    from specivo.services.inbound_mail.pipeline import process

    async def _run() -> str | None:
        async with task_session() as session:
            result = await process(session, message_id)
        return result.status if result is not None else None

    status: str | None = run_async(_run())
    return status


@celery_app.task(ignore_result=True)
def sweep_inbound_messages() -> int:
    """Queue the messages that are due but have no task; returns how many were queued."""
    queued: int = run_async(_sweep())
    return queued


async def _sweep() -> int:
    from specivo.services.inbound_mail.hand_off import hand_off
    from specivo.services.inbound_mail.pipeline import take_due_message_ids

    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Inbound mail sweep skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            due = await take_due_message_ids(session)
        queued = hand_off(due) if due else 0
    if queued:
        logger.info("Inbound mail sweep queued %d message(s)", queued)
    return queued


@celery_app.task(ignore_result=True)
def purge_inbound_mail() -> int:
    """Remove raw files and rows past their retention; returns how many raw files and rows went."""
    removed: int = run_async(_purge())
    return removed


async def _purge() -> int:
    from specivo.services.inbound_mail.retention import purge_inbound_mail as purge

    async with beat_lock(_PURGE_LOCK_KEY, _PURGE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Inbound mail purge skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            result = await purge(session)
    return result.raw_files + result.orphan_files + result.rows


@celery_app.task(ignore_result=True)
def poll_mail_sources() -> int:
    """Poll every active IMAP mail source once; returns how many messages were stored."""
    stored: int = run_async(_poll())
    return stored


async def _poll() -> int:
    from specivo.services.inbound_mail.sources.imap import poll_all

    async with beat_lock(_POLL_LOCK_KEY, _poll_lock_timeout()) as acquired:
        if not acquired:
            logger.debug("Mail source poll skipped: another worker holds the lock")
            return 0
        async with task_session() as session:
            results = await poll_all(session, lock_engine=session.bind, run_seconds=POLL_RUN_SECONDS)
    stored = sum(r.stored for r in results)
    if stored:
        logger.info("Mail source poll stored %d message(s)", stored)
    return stored
