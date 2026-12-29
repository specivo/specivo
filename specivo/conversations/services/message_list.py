"""The messages of a chat as a reader sees them, a page at a time, and the redaction of one.

In the order of their times (``occurred_at``, then the number), or of their
numbers, which is the order they arrived in: a late message has an old time
and a new number. The caller has checked that the reader may open the
conversation (:mod:`specivo.conversations.access`); redacted text is the
stored placeholder for every reader here, in the text and in what is told of
the attachments; a deleted message reads ``[deleted]``. A message that only an
export file brought says so, with who imported it. A search for words
looks at the texts and names of attachments too.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation, MessageKey, Thread
from specivo.conversations.models.message import PassageAttachment
from specivo.conversations.models.passage import STATE_DELETED, Passage, Speaker
from specivo.conversations.models.source import IngestBatch
from specivo.conversations.schemas.conversation import (
    AttachmentOut,
    MessageOut,
    MessageRedactOut,
    ReactionOut,
    ThreadOut,
)
from specivo.conversations.schemas.people import ParticipantUserOut
from specivo.conversations.schemas.transcript_review import PassageRedactIn
from specivo.conversations.services import ingest_hooks, message_attachments, message_reactions
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.conversations.services.passage_reads import reading_order, words_like
from specivo.conversations.services.speaker_names import speaker_names
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

_review = TranscriptReviewService()

type _Rows = Select[Passage, str | None, int | None, int | None, str | None, bool | None]


#: How many of the people behind a reaction a message names.
MAX_REACTORS = 20


@dataclass(frozen=True, slots=True)
class MessageFilters:
    """``since`` is inclusive, ``until`` exclusive; ``from_number`` starts the page order at that message.

    ``main_only``: only messages outside every thread. ``speaker``: the name in
    the chat as written, or several of them.
    """

    from_number: int | None = None
    since: datetime | None = None
    until: datetime | None = None
    thread_id: int | None = None
    main_only: bool = False
    speaker: str | tuple[str, ...] | None = None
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
    return await _out(session, reader, conversation.kind, [tuple(row) for row in rows]), total


async def redact(
    session: AsyncSession, conversation: Conversation, number: int, data: PassageRedactIn, actor: User
) -> MessageRedactOut:
    """Hide a span of message *number*, or all of it, and its history (``TranscriptReviewService.hide``)."""
    hidden = await _review.hide(session, conversation, number, data, actor)
    rows = (await session.execute(_messages(conversation).where(Passage.number == number))).all()
    if hidden.redaction_id is not None:
        await ingest_hooks.after_change(session, conversation, [IngestedMessage.of(row[0]) for row in rows])
    shown = await _out(session, actor, conversation.kind, [tuple(row) for row in rows])
    return MessageRedactOut(message=shown[0] if shown else None, redaction_id=hidden.redaction_id)


def _of(conversation: Conversation) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return Passage.kind == conversation.kind, Passage.conversation_id == conversation.id


def _messages(conversation: Conversation) -> _Rows:
    return (
        select(
            Passage,
            Speaker.label,
            Speaker.user_id,
            Speaker.external_participant_id,
            Thread.title,
            MessageKey.imported.label("imported"),
        )
        .outerjoin(Speaker, Speaker.id == Passage.speaker_id)
        .outerjoin(Thread, Thread.id == Passage.thread_id)
        .outerjoin(
            MessageKey,
            and_(MessageKey.conversation_id == conversation.id, MessageKey.external_id == Passage.external_id),
        )
        .where(*_of(conversation))
    )


async def speaker_labels(session: AsyncSession, conversation: Conversation) -> set[str]:
    """The names people have in the chat, as written."""
    return set(await session.scalars(select(Speaker.label).where(Speaker.conversation_id == conversation.id)))


def _narrowed(stmt: _Rows, filters: MessageFilters) -> _Rows:
    if filters.since is not None:
        stmt = stmt.where(Passage.occurred_at >= filters.since)
    if filters.until is not None:
        stmt = stmt.where(Passage.occurred_at < filters.until)
    if filters.thread_id is not None:
        stmt = stmt.where(Passage.thread_id == filters.thread_id)
    if filters.main_only:
        stmt = stmt.where(Passage.thread_id.is_(None))
    if filters.speaker is not None:
        names = (filters.speaker,) if isinstance(filters.speaker, str) else filters.speaker
        stmt = stmt.where(Speaker.label.in_(names))
    if filters.q and filters.q.strip():
        stmt = stmt.where(or_(words_like(Passage.text, filters.q), message_attachments.contains(filters.q)))
    return stmt


async def _out(session: AsyncSession, reader: User, kind: str, rows: list[tuple]) -> list[MessageOut]:
    files = await message_attachments.by_passage(session, kind, [row[0].id for row in rows])
    reactions = await message_reactions.by_passage(session, kind, [row[0].id for row in rows])
    names = await speaker_names(
        session, reader, {(p.speaker_id, label, uid, ext) for p, label, uid, ext, *_rest in rows if label is not None}
    )
    importers = await _importers(session, reader, [row[0] for row in rows if row[5]])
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
            imported=bool(imported),
            imported_by=importers.get(p.ingest_batch_id) if imported else None,
            truncated=p.truncated,
            is_reply=p.reply_to_external_id is not None,
            reply_to_number=p.reply_to_number,
            attachments=[_attachment_out(row) for row in files.get(p.id, [])],
            reactions=[
                ReactionOut(emoji=emoji, count=len(who), speaker_ids=who[:MAX_REACTORS])
                for emoji, who in reactions.get(p.id, {}).items()
            ],
            edited=p.source_version > 0,
            deleted=p.state == STATE_DELETED,
            state=p.state,
            lock_version=p.lock_version,
            created_at=p.created_at,
            updated_at=p.updated_at,
        )
        for p, label, _uid, _ext, title, imported in rows
    ]


async def _importers(
    session: AsyncSession, reader: User, messages: list[Passage]
) -> dict[int | None, ParticipantUserOut]:
    """Who imported each of *messages*, of one conversation, by its batch."""
    batches = {p.ingest_batch_id for p in messages if p.ingest_batch_id is not None}
    if not batches:
        return {}
    project_id = messages[0].project_id
    rows = await session.execute(
        select(IngestBatch.id, IngestBatch.imported_by_id).where(
            IngestBatch.id.in_(batches), IngestBatch.imported_by_id.is_not(None)
        )
    )
    by_batch = {batch_id: user_id for batch_id, user_id in rows.tuples() if user_id is not None}
    people = await ports.people().actors_out(session, reader, project_id, set(by_batch.values()))
    return {batch_id: people[user_id] for batch_id, user_id in by_batch.items()}


def _attachment_out(row: PassageAttachment) -> AttachmentOut:
    return AttachmentOut(
        kind=row.attachment_kind,
        filename=row.filename,
        content_type=row.content_type,
        size=row.size,
        duration_ms=row.duration_ms,
        text=row.text,
    )
