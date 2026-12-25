"""The incoming message log for administrators: list, detail, the raw message, "Process again".

The log is the ``inbound_messages`` table. Header values in it come from the
mail and are shown as text only (the pages escape them, the API answers them
as JSON strings). Listing is newest first with a cursor over
``(received_at, id)``, the order of ``ix_inbound_messages_received_at``.

- :func:`open_raw` gives an administrator the stored raw message while it is
  kept, and records ``inbound_message_raw_read``.
- :func:`original_for_journal` gives the same file to the author of the
  comment the message became, or to an administrator, while it is kept;
  anyone else, and everyone once the file is purged, is refused.
- :func:`reprocess` puts a ``failed`` message back to ``received`` with its
  attempts reset and queues it, recording ``inbound_message_reprocessed``.
  ``rejected``, ``ignored`` and ``processed`` messages are final and cannot be
  forced through, nor can a message still waiting for its own retry or one
  whose raw file is gone.

The routes decide who may call what (``specivo.api.v1.admin.inbound_mail``,
``specivo.web.pages.admin_inbound_mail``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.inbound_mail import InboundMessage, InboundReason, InboundStatus, MailSource
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.user import User
from specivo.services.browser_session import require_browser_session
from specivo.services.inbound_mail import hand_off, storage
from specivo.services.inbound_mail.intake import max_message_bytes
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

#: Rows per page of the log.
PAGE_SIZE = 50
PAGE_SIZE_MAX = 200


class RawGoneError(NotFoundError):
    """The raw message is no longer kept (purged after ``MAIL_IN_RAW_RETENTION_DAYS``, or never stored)."""


@dataclass(frozen=True, slots=True)
class LogFilter:
    """What the log shows; every field optional."""

    status: str | None = None
    reason: str | None = None
    source_id: int | None = None
    #: Received on or after this day (UTC).
    since: date | None = None
    #: Received on or before this day (UTC).
    until: date | None = None


@dataclass(frozen=True, slots=True)
class LogRow:
    """One line of the log."""

    message: InboundMessage
    source_name: str | None
    sender_name: str | None
    issue_key: str | None


@dataclass(frozen=True, slots=True)
class LogPage:
    """One page of the log and the cursor of the next one (None at the end)."""

    rows: list[LogRow]
    next_cursor: str | None


def encode_cursor(received_at: datetime, row_id: int) -> str:
    """The cursor after the row (*received_at*, *row_id*)."""
    raw = f"{received_at.astimezone(UTC).isoformat()}|{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    """The position a cursor names; ``ValidationError`` for one this module did not write."""
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
        stamp, _sep, row_id = text.partition("|")
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is None:
            raise ValueError("naive")
        position = int(row_id)
        if not 0 < position < 2**63:
            raise ValueError("out of range")
        return at, position
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(_("This page link is not valid any more"), field="cursor") from exc


def _filtered(stmt: Select[Any], wanted: LogFilter) -> Select[Any]:
    if wanted.status:
        stmt = stmt.where(InboundMessage.status == wanted.status)
    if wanted.reason:
        stmt = stmt.where(InboundMessage.reason == wanted.reason)
    if wanted.source_id is not None:
        stmt = stmt.where(InboundMessage.source_id == wanted.source_id)
    if wanted.since is not None:
        stmt = stmt.where(InboundMessage.received_at >= datetime.combine(wanted.since, time.min, tzinfo=UTC))
    if wanted.until is not None and wanted.until < date.max:  # the last day there is: no upper bound
        end = datetime.combine(wanted.until, time.min, tzinfo=UTC) + timedelta(days=1)
        stmt = stmt.where(InboundMessage.received_at < end)
    return stmt


def _log_select() -> Select[Any]:
    return cast(
        "Select[Any]",
        select(InboundMessage, MailSource.name, User.display_name, Issue.project_key, Issue.sequence_number)
        .outerjoin(MailSource, MailSource.id == InboundMessage.source_id)
        .outerjoin(User, User.id == InboundMessage.sender_user_id)
        .outerjoin(Issue, Issue.id == InboundMessage.issue_id),
    )


def _row(found: Any) -> LogRow:
    message, source_name, sender_name, project_key, number = found
    issue_key = f"{project_key}-{number}" if project_key and number is not None else None
    return LogRow(message=message, source_name=source_name, sender_name=sender_name, issue_key=issue_key)


async def list_messages(
    session: AsyncSession, wanted: LogFilter, *, cursor: str | None = None, limit: int = PAGE_SIZE
) -> LogPage:
    """One page of the log, newest first."""
    limit = max(1, min(limit, PAGE_SIZE_MAX))
    stmt = _filtered(_log_select(), wanted)
    if cursor:
        at, row_id = decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                InboundMessage.received_at < at,
                and_(InboundMessage.received_at == at, InboundMessage.id < row_id),
            )
        )
    stmt = stmt.order_by(InboundMessage.received_at.desc(), InboundMessage.id.desc()).limit(limit + 1)
    rows = [_row(found) for found in (await session.execute(stmt)).all()]
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1].message
        next_cursor = encode_cursor(last.received_at, last.id)
    return LogPage(rows=rows, next_cursor=next_cursor)


async def get_message(session: AsyncSession, message_id: int) -> LogRow:
    """Message *message_id* with its source, sender and issue; ``NotFoundError`` when there is none."""
    found = (await session.execute(_log_select().where(InboundMessage.id == message_id))).one_or_none()
    if found is None:
        raise NotFoundError(_("Message not found"))
    return _row(found)


def can_reprocess(message: InboundMessage) -> bool:
    """Whether "Process again" applies: a ``failed`` message no retry is waiting for, whose file is kept."""
    return (
        message.status == InboundStatus.FAILED.value
        and message.next_attempt_at is None
        and message.raw_path is not None
    )


async def _read(message: InboundMessage) -> bytes:
    if message.raw_path is None:
        raise RawGoneError(_("The original message is no longer kept"))
    try:
        return await asyncio.to_thread(storage.read_raw, message.raw_path, limit=max_message_bytes())
    except (FileNotFoundError, storage.RawFileError) as exc:
        raise RawGoneError(_("The original message is no longer kept")) from exc


async def open_raw(
    session: AsyncSession, message: InboundMessage, *, actor: User, request: Request | None = None
) -> bytes:
    """The stored raw *message* for an administrator; audited. ``RawGoneError`` once it is purged."""
    raw = await _read(message)
    await SecurityAuditService().log_event(
        session,
        AuditEvent.INBOUND_MESSAGE_RAW_READ,
        user_id=actor.id,
        resource_type="inbound_message",
        resource_id=message.id,
        details={"inbound_message_id": message.id, "source_id": message.source_id},
        request=request,
    )
    return raw


async def original_for_journal(
    session: AsyncSession, journal_id: int, *, reader: User, is_admin: bool, request: Request | None = None
) -> bytes:
    """The raw message comment *journal_id* was created from, for its author or an administrator.

    An administrator reading someone else's mail needs a browser session and is
    audited, like the log's raw download (``inbound_message_raw_read``; the
    caller commits); the author reading their own, also with an API key, is not.
    Anyone else gets ``PermissionDeniedError``, a
    comment that came by no mail ``NotFoundError``, and a purged file
    :class:`RawGoneError`.
    """
    found = (
        await session.execute(
            select(InboundMessage, Journal.user_id)
            .join(Journal, Journal.id == InboundMessage.journal_id)
            .where(InboundMessage.journal_id == journal_id)
            .order_by(InboundMessage.id)
            .limit(1)
        )
    ).one_or_none()
    if found is None:
        raise NotFoundError(_("This comment did not come by e-mail"))
    message, author_id = found
    if author_id == reader.id:
        return await _read(message)
    if not is_admin:
        raise PermissionDeniedError(_("Only the comment's author and administrators can open the original message"))
    # Someone else's mail, with their reply token in it: like the log's raw download, a browser session only.
    require_browser_session(reader.id)
    return await open_raw(session, message, actor=reader, request=request)


async def reprocess(
    session: AsyncSession, message: InboundMessage, *, actor: User, request: Request | None = None
) -> None:
    """Process a final ``failed`` *message* again from the start; audited. Does not commit.

    Raises ``ValidationError`` for any other message. The row is locked first,
    so a purge of its raw file at the same time cannot slip in between.
    """
    await session.refresh(message, with_for_update=True)
    if not can_reprocess(message):
        if message.status != InboundStatus.FAILED.value:
            raise ValidationError(_("Only a failed message can be processed again"), field="status")
        if message.raw_path is None:
            raise ValidationError(_("The original message is no longer kept"), field="raw")
        raise ValidationError(_("This message is still waiting for its next attempt"), field="status")
    previous_reason = message.reason
    message.status = InboundStatus.RECEIVED.value
    message.reason = None
    message.error = None
    message.attempts = 0
    message.next_attempt_at = None
    message.claimed_at = None
    message.queued_at = None
    message.processed_at = None
    # What the failed attempt decided; the new run decides again (an earlier end leaves none behind).
    message.handler = None
    message.trust_level = None
    message.sender_user_id = None
    message.project_id = None
    await session.flush()
    hand_off.queue_after_commit(session, [message.id])
    await SecurityAuditService().log_event(
        session,
        AuditEvent.INBOUND_MESSAGE_REPROCESSED,
        user_id=actor.id,
        resource_type="inbound_message",
        resource_id=message.id,
        details={"inbound_message_id": message.id, "previous_reason": previous_reason},
        request=request,
    )


#: The reasons the log's filter offers (the handlers may add their own; any code is accepted).
KNOWN_REASONS: tuple[str, ...] = tuple(reason.value for reason in InboundReason)
STATUSES: tuple[str, ...] = tuple(status.value for status in InboundStatus)


async def originals_kept(session: AsyncSession, journal_ids: list[int]) -> set[int]:
    """Of *journal_ids*, the comments whose original message is still kept (for the issue page's link)."""
    if not journal_ids:
        return set()
    found = await session.execute(
        select(InboundMessage.journal_id).where(
            InboundMessage.journal_id.in_(journal_ids), InboundMessage.raw_path.is_not(None)
        )
    )
    return {int(journal_id) for journal_id in found.scalars().all() if journal_id is not None}
