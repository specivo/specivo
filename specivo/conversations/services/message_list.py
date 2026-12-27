"""The messages of a chat as a reader sees them, a page at a time, and the redaction of one.

In the order of their times (``occurred_at``, then the number), or of their
numbers, which is the order they arrived in: a late message has an old time
and a new number. The caller has checked that the reader may open the
conversation (:mod:`specivo.conversations.access`); redacted text is the
stored placeholder for every reader here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, Select, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, Thread
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.schemas.conversation import MessageOut, MessageRedactOut, ThreadOut
from specivo.conversations.schemas.transcript_review import PassageRedactIn
from specivo.conversations.services.passage_reads import escape_like, reading_order
from specivo.conversations.services.speaker_service import speaker_names
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

_review = TranscriptReviewService()

type _Rows = Select[Passage, str | None, int | None, int | None, str | None]


@dataclass(frozen=True, slots=True)
class MessageFilters:
    """``since`` is inclusive, ``until`` exclusive; ``from_number`` starts the page order at that message."""

    from_number: int | None = None
    since: datetime | None = None
    until: datetime | None = None
    thread_id: int | None = None
    speaker: str | None = None
    q: str | None = None
    by_number: bool = False


async def list_messages(
    session: AsyncSession, conversation: Conversation, reader: User, filters: MessageFilters, offset: int, limit: int
) -> tuple[list[MessageOut], int]:
    """A page of the messages, and how many match."""
    stmt = _narrowed(_messages(conversation), filters)
    order = (Passage.number,) if filters.by_number else reading_order(conversation.kind)
    if filters.from_number is not None:
        start = (
            await session.execute(
                select(*order).where(*_of(conversation), Passage.number == filters.from_number).limit(1)
            )
        ).first()
        if start is None:
            raise ValidationError(_("The conversation has no message with this number"), field="from_number")
        stmt = stmt.where(tuple_(*order) >= tuple_(*start))
    total = int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = (await session.execute(stmt.order_by(*order).offset(offset).limit(limit))).all()
    return await _out(session, reader, [tuple(row) for row in rows]), total


async def redact(
    session: AsyncSession, conversation: Conversation, number: int, data: PassageRedactIn, actor: User
) -> MessageRedactOut:
    """Hide a span of message *number*, or all of it, and its history (``TranscriptReviewService.hide``)."""
    hidden = await _review.hide(session, conversation, number, data, actor)
    rows = (await session.execute(_messages(conversation).where(Passage.number == number))).all()
    shown = await _out(session, actor, [tuple(row) for row in rows])
    return MessageRedactOut(message=shown[0] if shown else None, redaction_id=hidden.redaction_id)


def _of(conversation: Conversation) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return Passage.kind == conversation.kind, Passage.conversation_id == conversation.id


def _messages(conversation: Conversation) -> _Rows:
    return (
        select(Passage, Speaker.label, Speaker.user_id, Speaker.external_participant_id, Thread.title)
        .outerjoin(Speaker, Speaker.id == Passage.speaker_id)
        .outerjoin(Thread, Thread.id == Passage.thread_id)
        .where(*_of(conversation))
    )


def _narrowed(stmt: _Rows, filters: MessageFilters) -> _Rows:
    if filters.since is not None:
        stmt = stmt.where(Passage.occurred_at >= filters.since)
    if filters.until is not None:
        stmt = stmt.where(Passage.occurred_at < filters.until)
    if filters.thread_id is not None:
        stmt = stmt.where(Passage.thread_id == filters.thread_id)
    if filters.speaker is not None:
        stmt = stmt.where(Speaker.label == filters.speaker)
    if filters.q:
        stmt = stmt.where(Passage.text.ilike(f"%{escape_like(filters.q)}%", escape="\\"))
    return stmt


async def _out(session: AsyncSession, reader: User, rows: list[tuple]) -> list[MessageOut]:
    names = await speaker_names(
        session, reader, {(p.speaker_id, label, uid, ext) for p, label, uid, ext, _title in rows if label is not None}
    )
    return [
        MessageOut(
            number=p.number,
            occurred_at=p.occurred_at,
            speaker=label,
            speaker_name=names.get(p.speaker_id),
            speaker_id=p.speaker_id,
            thread=ThreadOut(id=p.thread_id, title=title) if p.thread_id is not None else None,
            text=p.text,
            text_origin=p.text_origin,
            truncated=p.truncated,
            is_reply=p.reply_to_external_id is not None,
            reply_to_number=p.reply_to_number,
            state=p.state,
            lock_version=p.lock_version,
            created_at=p.created_at,
            updated_at=p.updated_at,
        )
        for p, label, _uid, _ext, title in rows
    ]
