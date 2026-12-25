"""``process()``: take one stored message through parsing, classification and the handlers.

Rules that hold for every handler:

1. **Classification runs before any handler.** Own mail, loops, bounces,
   automatic replies, list mail and spam are stored with their class and end
   as ``ignored``; they never reach a handler.
2. **One message, one handler.** The handlers are asked in priority order;
   the first whose ``claim()`` returns a :class:`Claim` owns the message.
   Nobody claims it: ``ignored / unmatched``.
3. **The handler's work and the outcome are one transaction.** The pipeline
   commits the handler's writes together with the outcome. A handler that
   raises, or answers ``failed``, has its writes rolled back, and the message
   is retried. That gives exactly-once results.
4. **Retries only for technical failures**: ``failed`` with ``attempts`` + 1
   and ``next_attempt_at`` after a back-off, at most :data:`MAX_ATTEMPTS`
   attempts. ``rejected`` and ``ignored`` are final and never retried.

**Claiming.** A message is processed in two transactions. The first takes the
row with ``FOR UPDATE SKIP LOCKED`` (so a second worker skips it), counts the
attempt, sets ``processing`` and commits: an attempt that kills its worker is
still counted, so a message that crashes the worker stops after
:data:`MAX_ATTEMPTS`. The second locks the row again and goes on only while
the row still carries this attempt's number; it holds the lock until the
outcome commits. The sweeper reclaims a ``processing`` row whose claim is
older than :data:`STALE_CLAIM_SECONDS`; the attempt number fences off a slow
worker that comes back after that.

While the instance switch ``mail_in.enabled`` is off nothing is processed:
messages stay ``received``.

Logs carry the message id, status, reason and handler; never addresses,
subjects, bodies or a handler's claim data.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, Select, and_, event, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.error_text import describe_error
from specivo.core.utils import utcnow
from specivo.models.inbound_mail import (
    ERROR_MAX,
    InboundMessage,
    InboundReason,
    InboundStatus,
    MailSource,
)
from specivo.services.inbound_mail import health, notices, parse_guard, registry, storage
from specivo.services.inbound_mail.auth_results import read_auth_results
from specivo.services.inbound_mail.classify import classify_delivery
from specivo.services.inbound_mail.intake import max_message_bytes
from specivo.services.inbound_mail.parsing import ParsedMail, UnparseableMailError
from specivo.services.inbound_mail.registry import Claim, HandlerError, InboundHandler, Outcome
from specivo.services.inbound_mail.settings import load_mail_in_settings, mail_in_enabled

logger = logging.getLogger(__name__)

#: Attempts a message gets before it stays ``failed``.
MAX_ATTEMPTS = 5
#: Seconds before the next attempt, by the number of attempts made so far (the last value repeats).
BACKOFF_SECONDS = (60, 300, 900, 3600)
#: A ``processing`` claim older than this is taken to be lost (longer than the task's hard time limit).
STALE_CLAIM_SECONDS = 900
#: A ``received`` row older than this is taken to have lost its hand-off.
STALE_RECEIVED_SECONDS = 120
#: Rows one sweep queues at most.
SWEEP_BATCH = 200


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """How an attempt ended."""

    status: str
    reason: str | None = None
    handler: str | None = None


@dataclass(frozen=True, slots=True)
class _Final:
    """An end the pipeline decides itself, before or instead of a handler."""

    status: InboundStatus
    reason: InboundReason


class _HandlerFailedError(Exception):
    """A handler raised, returned something that is not an outcome, or answered ``failed``."""

    def __init__(self, handler: str, error: str, reason: str | None = None) -> None:
        super().__init__(error)
        self.handler = handler
        self.error = error
        self.reason = reason
        self.mail: ParsedMail | None = None


def backoff(attempts: int) -> timedelta:
    """The wait before the next attempt after *attempts* attempts."""
    index = min(max(attempts, 1), len(BACKOFF_SECONDS)) - 1
    return timedelta(seconds=BACKOFF_SECONDS[index])


def _claimable(now: datetime) -> ColumnElement[bool]:
    return or_(
        InboundMessage.status == InboundStatus.RECEIVED.value,
        and_(InboundMessage.status == InboundStatus.FAILED.value, InboundMessage.next_attempt_at <= now),
        and_(
            InboundMessage.status == InboundStatus.PROCESSING.value,
            InboundMessage.claimed_at < now - timedelta(seconds=STALE_CLAIM_SECONDS),
        ),
    )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


async def process(session: AsyncSession, message_id: int, *, now: datetime | None = None) -> ProcessResult | None:
    """Process the message *message_id* if it is due; None when there was nothing to do.

    Nothing to do: incoming mail is switched off, the message is final or not
    due yet, or another worker holds it. Commits.
    """
    if not await mail_in_enabled(session):
        await session.rollback()
        return None
    attempt = await _claim(session, message_id, now or utcnow())
    if attempt is None:
        return None
    try:
        return await _run(session, message_id, attempt)
    except _HandlerFailedError as failure:
        return await _fail(session, message_id, attempt, failure.reason or InboundReason.HANDLER_ERROR, failure)
    except Exception as exc:  # noqa: BLE001 - record the failed attempt and retry
        error = describe_error(exc)
        logger.warning(
            "Inbound message %d: pipeline failed (%s)", message_id, error, extra={"inbound_message_id": message_id}
        )
        return await _fail(session, message_id, attempt, InboundReason.PIPELINE_ERROR, _HandlerFailedError("", error))


async def due_message_ids(session: AsyncSession, *, now: datetime | None = None, limit: int = SWEEP_BATCH) -> list[int]:
    """Messages the sweeper should queue: hand-off lost, retry due, or claim gone stale. Empty while switched off."""
    if not await mail_in_enabled(session):
        return []
    now = now or utcnow()
    rows = await session.execute(_due(now).limit(limit))
    return list(rows.scalars().all())


def _due(now: datetime) -> Select[int]:
    stale = now - timedelta(seconds=STALE_RECEIVED_SECONDS)
    return (
        select(InboundMessage.id)
        .where(
            _claimable(now),
            or_(InboundMessage.status != InboundStatus.RECEIVED.value, InboundMessage.received_at < stale),
            # Queued by an earlier sweep and still waiting in the broker: not again yet.
            or_(InboundMessage.queued_at.is_(None), InboundMessage.queued_at < stale),
        )
        .order_by(InboundMessage.received_at)
    )


async def take_due_message_ids(
    session: AsyncSession, *, now: datetime | None = None, limit: int = SWEEP_BATCH
) -> list[int]:
    """The sweeper's batch: :func:`due_message_ids`, marked queued so the next sweeps skip them for a while. Commits.

    Rows a worker holds right now are skipped (``SKIP LOCKED``).
    """
    if not await mail_in_enabled(session):
        await session.rollback()
        return []
    now = now or utcnow()
    ids = list((await session.execute(_due(now).limit(limit).with_for_update(skip_locked=True))).scalars().all())
    if ids:
        await session.execute(update(InboundMessage).where(InboundMessage.id.in_(ids)).values(queued_at=now))
    await session.commit()
    return ids


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------


async def _claim(session: AsyncSession, message_id: int, now: datetime) -> int | None:
    """Count an attempt on the row and mark it ``processing``; returns the attempt number. Commits."""
    row = (
        await session.execute(
            select(InboundMessage)
            .where(InboundMessage.id == message_id, _claimable(now))
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        await session.rollback()
        return None
    if row.attempts >= MAX_ATTEMPTS:
        # The last attempt never finished (its worker died): give up.
        row.status = InboundStatus.FAILED.value
        row.reason = InboundReason.MAX_ATTEMPTS.value
        row.next_attempt_at = None
        row.claimed_at = None
        row.processed_at = now
        await session.commit()
        _log_end(message_id, row.status, row.reason, row.handler)
        await health.message_failed(session, message_id)
        return None
    row.status = InboundStatus.PROCESSING.value
    row.attempts += 1
    row.claimed_at = now
    row.next_attempt_at = None
    attempt = row.attempts
    await session.commit()
    return attempt


async def _locked_row(session: AsyncSession, message_id: int, attempt: int) -> InboundMessage | None:
    """The row, locked, while it still belongs to *attempt*."""
    return (
        await session.execute(
            select(InboundMessage)
            .where(
                InboundMessage.id == message_id,
                InboundMessage.status == InboundStatus.PROCESSING.value,
                InboundMessage.attempts == attempt,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


# ---------------------------------------------------------------------------
# One attempt
# ---------------------------------------------------------------------------


async def _run(session: AsyncSession, message_id: int, attempt: int) -> ProcessResult | None:
    row = await _locked_row(session, message_id, attempt)
    if row is None:
        # Reclaimed by a later attempt meanwhile: that one owns it now.
        await session.rollback()
        return None
    loaded = await _load(row)
    if isinstance(loaded, _Final):
        return await _finish(session, row, loaded.status, loaded.reason)
    mail = await _classified(session, loaded, row)
    if isinstance(mail, _Final):
        return await _finish(session, row, mail.status, mail.reason)
    picked = _pick_handler(mail, row)
    if picked is None:
        return await _finish(session, row, InboundStatus.IGNORED, InboundReason.UNMATCHED)
    handler, claim = picked
    row.handler = handler.key
    try:
        outcome = await _run_handler(session, handler, mail, row, claim)
    except _HandlerFailedError as failure:
        if attempt >= MAX_ATTEMPTS and handler.key == "reply":
            failure.mail = mail
        raise
    await _commit_outcome(session, row, outcome)
    result = ProcessResult(status=row.status, reason=row.reason, handler=row.handler)
    _log_end(message_id, result.status, result.reason, result.handler)
    if result.reason == InboundReason.TOKEN_INVALID.value:
        await health.token_rejected(session)
    if outcome.notice is not None:
        await notices.send_notice(session, row, outcome.notice)
    return result


async def _load(row: InboundMessage) -> ParsedMail | _Final:
    """The parsed message, or how the attempt ends when it cannot be read."""
    if row.raw_path is None:
        return _Final(InboundStatus.FAILED, InboundReason.RAW_MISSING)
    try:
        raw = await asyncio.to_thread(storage.read_raw, row.raw_path, limit=max_message_bytes())
    except FileNotFoundError:
        return _Final(InboundStatus.FAILED, InboundReason.RAW_MISSING)
    except storage.RawFileTooLargeError:
        return _Final(InboundStatus.REJECTED, InboundReason.TOO_LARGE)
    except storage.RawFileError:
        # Not a name this storage writes: nothing to read, ever.
        return _Final(InboundStatus.FAILED, InboundReason.RAW_MISSING)
    try:
        return await parse_guard.parse_with_deadline(raw)
    except UnparseableMailError as exc:
        logger.info("Inbound message %d is unparseable: %s", row.id, exc, extra={"inbound_message_id": row.id})
        return _Final(InboundStatus.REJECTED, InboundReason.UNPARSEABLE)


async def _source_trusts_auth_results(session: AsyncSession, source_id: int | None) -> bool:
    """Whether ``Authentication-Results`` are read on mail from *source_id* (``trust_auth_results``).

    Mail fed in by hand (no source: the operator's own command) is read as before.
    """
    if source_id is None:
        return True
    trusted = await session.scalar(select(MailSource.trust_auth_results).where(MailSource.id == source_id))
    return bool(trusted)


async def _classified(session: AsyncSession, mail: ParsedMail, row: InboundMessage) -> ParsedMail | _Final:
    """*mail* with its envelope and trusted authentication results, or ``ignored`` when it is not ``normal``.

    The class (and the signal that decided it) is recorded on *row* either way;
    a message that is not ``normal`` is never offered to a handler.
    """
    settings = await load_mail_in_settings(session)
    mail, classification = await classify_delivery(session, mail, row, settings)
    row.classification = classification.kind.value
    if not classification.is_normal:
        row.details = {**(row.details or {}), "classified_by": classification.signal}
        return _Final(InboundStatus.IGNORED, InboundReason(classification.kind.value))
    trusted_ids = settings.authserv_ids if await _source_trusts_auth_results(session, row.source_id) else ()
    auth = read_auth_results(mail, trusted_ids)
    row.auth_results = auth.to_json()
    row.from_address, row.from_name = mail.from_address, mail.from_name
    return dataclasses.replace(mail, auth=auth, reply_address_template=settings.reply_address_template)


def _pick_handler(mail: ParsedMail, row: InboundMessage) -> tuple[InboundHandler, Claim] | None:
    """The first handler, in priority order, that claims the message."""
    for handler in registry.handlers():
        claim = _ask(handler, mail, row)
        if claim is not None:
            return handler, claim
    return None


def _ask(handler: InboundHandler, mail: ParsedMail, row: InboundMessage) -> Claim | None:
    """*handler*'s claim; a raising or malformed ``claim()`` counts as no claim, so it cannot stop the others."""
    try:
        claim = handler.claim(mail, row)
    except Exception as exc:  # noqa: BLE001 - one broken handler must not hold up every message
        logger.warning(
            "Inbound message %d: claim() of handler %s raised %s; asking the next handler",
            row.id,
            handler.key,
            describe_error(exc),
            extra={"inbound_message_id": row.id, "handler": handler.key},
        )
        return None
    if claim is not None and not isinstance(claim, Claim):
        logger.warning("Inbound message %d: claim() of handler %s returned no Claim", row.id, handler.key)
        return None
    return claim


class _HandlerCommitError(RuntimeError):
    """A handler tried to commit; its writes must commit together with the outcome."""


@contextmanager
def _commits_refused(session: AsyncSession) -> Iterator[None]:
    """Make a ``commit()`` inside the block raise (before anything is written), so the attempt fails."""

    def refuse(sync_session: Session) -> None:
        if not sync_session.in_nested_transaction():
            raise _HandlerCommitError("a handler may not commit")

    event.listen(session.sync_session, "before_commit", refuse)
    try:
        yield
    finally:
        event.remove(session.sync_session, "before_commit", refuse)


async def _run_handler(
    session: AsyncSession, handler: InboundHandler, mail: ParsedMail, row: InboundMessage, claim: Claim
) -> Outcome:
    transaction = session.sync_session.get_transaction()
    try:
        with _commits_refused(session):
            outcome = await handler.process(session, mail, row, claim)
    except Exception as exc:
        error = describe_error(exc)
        logger.warning(
            "Inbound message %d: handler %s raised %s",
            row.id,
            handler.key,
            error,
            extra={"inbound_message_id": row.id, "handler": handler.key},
        )
        raise _HandlerFailedError(handler.key, error) from exc
    if session.sync_session.get_transaction() is not transaction:
        # It rolled back (or began anew): the row lock and the fence are gone with that transaction.
        raise _HandlerFailedError(handler.key, "process() ended the pipeline's transaction")
    if not isinstance(outcome, Outcome):
        raise _HandlerFailedError(handler.key, "process() returned something that is not an Outcome")
    if outcome.status == "failed":
        raise _HandlerFailedError(handler.key, "handler reported a failure", outcome.reason)
    return outcome


async def _commit_outcome(session: AsyncSession, row: InboundMessage, outcome: Outcome) -> None:
    try:
        _apply(row, outcome)
        await session.commit()
    except BaseException as exc:
        # A lost commit acknowledgement can leave a committed row. Keep its file
        # and let the attachment sweep remove it if the transaction did roll back.
        uncertain = isinstance(exc, asyncio.CancelledError) or (
            isinstance(exc, DBAPIError) and exc.connection_invalidated
        )
        if outcome.on_rollback is not None and not uncertain:
            outcome.on_rollback()
        raise


def _apply(row: InboundMessage, outcome: Outcome) -> None:
    row.status = outcome.status
    row.reason = outcome.reason
    row.trust_level = outcome.trust_level
    row.sender_user_id = outcome.sender_user_id
    row.project_id = outcome.project_id
    row.issue_id = outcome.issue_id
    row.journal_id = outcome.journal_id
    details = {**(row.details or {}), **outcome.details}
    if outcome.notice is not None:
        # Recorded for the notice service, which applies the silence and rate rules; the context stays out.
        details["notice"] = {"to_user_id": outcome.notice.to_user_id, "template": outcome.notice.template}
    row.details = details
    row.error = None
    row.claimed_at = None
    row.next_attempt_at = None
    row.processed_at = utcnow()


async def _finish(
    session: AsyncSession, row: InboundMessage, status: InboundStatus, reason: InboundReason
) -> ProcessResult:
    """End the attempt with a result the pipeline decided (no handler work to keep). Commits."""
    row.status = status.value
    row.reason = reason.value
    row.claimed_at = None
    row.next_attempt_at = None
    row.processed_at = utcnow()
    await session.commit()
    result = ProcessResult(status=row.status, reason=row.reason, handler=row.handler)
    _log_end(row.id, result.status, result.reason, result.handler)
    if status == InboundStatus.FAILED:
        await health.message_failed(session, row.id)
    if reason == InboundReason.TOO_LARGE and row.raw_path is not None:
        await notices.send_core_refusal(session, row.id, reason, raw_path=row.raw_path)
    return result


async def _fail(
    session: AsyncSession, message_id: int, attempt: int, reason: str, failure: _HandlerFailedError
) -> ProcessResult | None:
    """Roll the attempt back and record a technical failure: retried later, or final after the last attempt."""
    await session.rollback()
    now = utcnow()
    final = attempt >= MAX_ATTEMPTS
    status = InboundStatus.FAILED.value
    stored_reason = InboundReason.MAX_ATTEMPTS.value if final else str(reason)
    result = await session.execute(
        update(InboundMessage)
        .where(
            InboundMessage.id == message_id,
            InboundMessage.status == InboundStatus.PROCESSING.value,
            InboundMessage.attempts == attempt,
        )
        .values(
            status=status,
            reason=stored_reason,
            handler=failure.handler or None,
            error=failure.error[:ERROR_MAX],
            claimed_at=None,
            next_attempt_at=None if final else now + backoff(attempt),
            processed_at=now if final else None,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if not getattr(result, "rowcount", 0):
        return None
    _log_end(message_id, status, stored_reason, failure.handler or None)
    if final:
        await health.message_failed(session, message_id)
    if final and failure.mail is not None:
        await notices.send_core_refusal(session, message_id, InboundReason.MAX_ATTEMPTS, mail=failure.mail)
    return ProcessResult(status=status, reason=stored_reason, handler=failure.handler or None)


def _log_end(message_id: int, status: str, reason: str | None, handler: str | None) -> None:
    logger.info(
        "Inbound message %d %s: %s",
        message_id,
        status,
        reason or "-",
        extra={"inbound_message_id": message_id, "status": status, "reason": reason, "handler": handler},
    )


__all__ = [
    "BACKOFF_SECONDS",
    "MAX_ATTEMPTS",
    "STALE_CLAIM_SECONDS",
    "STALE_RECEIVED_SECONDS",
    "HandlerError",
    "ProcessResult",
    "backoff",
    "due_message_ids",
    "process",
]
