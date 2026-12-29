"""The messages of a chat as a reader sees them, a page at a time, and the redaction of one.

In the order of their times (``occurred_at``, then the number), or of their
numbers, which is the order they arrived in: a late message has an old time
and a new number. The caller has checked that the reader may open the
conversation (:mod:`specivo.conversations.access`); redacted text is the
stored placeholder for every reader here, in the text and in what is told of
the attachments; a deleted message reads ``[deleted]``. A message that only an
export file brought says so, with who imported it. A search for words
looks at the texts and names of attachments too.

:func:`read_window` is what a page shows: some messages before or after a
known one, or around it, with what they answer and the size of their threads.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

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


# ---------------------------------------------------------------------------
# A page's window
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WindowAsk:
    """Which messages: the last ones, those *before* or *after* a message, or those *around* one; *filters* narrow it.

    At most one of the three numbers is given. ``numbers``: exactly these messages instead.
    """

    before: int | None = None
    after: int | None = None
    around: int | None = None
    numbers: tuple[int, ...] = ()
    filters: MessageFilters = field(default_factory=MessageFilters)
    limit: int = 50


@dataclass(frozen=True, slots=True)
class MessageWindow:
    """The messages by time, whether there are more on either side, and what the messages refer to.

    ``answered``: the messages answered by those of the window, by number.
    ``thread_sizes``: how many messages each thread named here has, by the thread's id.
    ``found``: false when the message asked *around* is not there (any more); the last messages come instead.
    """

    items: list[MessageOut]
    has_older: bool = False
    has_newer: bool = False
    answered: dict[int, MessageOut] = field(default_factory=dict)
    thread_sizes: dict[int, int] = field(default_factory=dict)
    found: bool = True


async def read_window(session: AsyncSession, conversation: Conversation, reader: User, ask: WindowAsk) -> MessageWindow:
    """The messages *ask* names, in a number of statements that does not depend on how many there are."""
    if ask.numbers:
        stmt = _messages(conversation).where(Passage.number.in_(ask.numbers))
        rows = [tuple(r) for r in await session.execute(stmt.order_by(*reading_order(conversation.kind)))]
        return await _window(session, conversation, reader, rows)
    pivot = ask.before or ask.after or ask.around
    start = await _place_of(session, conversation, pivot) if pivot is not None else None
    if start is None:
        rows, more = await _beside(session, conversation, ask, None, older=True)
        return await _window(session, conversation, reader, rows, has_older=more, found=pivot is None)
    if ask.before:
        rows, more = await _beside(session, conversation, ask, start, older=True)
        return await _window(session, conversation, reader, rows, has_older=more, has_newer=True)
    if ask.after:
        rows, more = await _beside(session, conversation, ask, start, older=False)
        return await _window(session, conversation, reader, rows, has_older=True, has_newer=more)
    half = max(ask.limit // 2, 1)
    before, more_before = await _beside(session, conversation, ask, start, older=True, limit=half)
    after, more_after = await _beside(session, conversation, ask, start, older=False, limit=half, inclusive=True)
    return await _window(session, conversation, reader, [*before, *after], has_older=more_before, has_newer=more_after)


async def _place_of(session: AsyncSession, conversation: Conversation, number: int) -> tuple[Any, ...] | None:
    order = reading_order(conversation.kind)
    row = (await session.execute(select(*order).where(*_of(conversation), Passage.number == number))).first()
    return tuple(row) if row is not None else None


async def _beside(
    session: AsyncSession,
    conversation: Conversation,
    ask: WindowAsk,
    start: tuple[Any, ...] | None,
    *,
    older: bool,
    limit: int | None = None,
    inclusive: bool = False,
) -> tuple[list[tuple], bool]:
    """The nearest messages on one side of *start* (None: of the end), by time, and whether there are more."""
    order = reading_order(conversation.kind)
    stmt = _narrowed(_messages(conversation), ask.filters)
    if start is not None:
        here, there = tuple_(*order), tuple_(*start)
        newer = here >= there if inclusive else here > there
        stmt = stmt.where(here < there if older else newer)
    wanted = limit or ask.limit
    by = [column.desc() for column in order] if older else order
    rows = [tuple(r) for r in await session.execute(stmt.order_by(*by).limit(wanted + 1))]
    more, rows = len(rows) > wanted, rows[:wanted]
    return rows[::-1] if older else rows, more


async def _window(
    session: AsyncSession,
    conversation: Conversation,
    reader: User,
    rows: Sequence[tuple],
    *,
    has_older: bool = False,
    has_newer: bool = False,
    found: bool = True,
) -> MessageWindow:
    """*rows* and the messages they answer as *reader* sees them, read together."""
    here = {row[0].number for row in rows}
    answered = {row[0].reply_to_number for row in rows if row[0].reply_to_number is not None}
    others: list[tuple] = []
    if answered - here:
        stmt = _messages(conversation).where(Passage.number.in_(sorted(answered - here)))
        others = [tuple(r) for r in await session.execute(stmt)]
    out = await _out(session, reader, conversation.kind, [*rows, *others])
    by_number = {message.number: message for message in out}
    return MessageWindow(
        items=out[: len(rows)],
        has_older=has_older,
        has_newer=has_newer,
        answered={number: by_number[number] for number in answered if number in by_number},
        thread_sizes=await _thread_sizes(session, conversation, {m.thread.id for m in out if m.thread is not None}),
        found=found,
    )


async def _thread_sizes(session: AsyncSession, conversation: Conversation, ids: Collection[int]) -> dict[int, int]:
    if not ids:
        return {}
    rows = await session.execute(
        select(Passage.thread_id, func.count())
        .where(*_of(conversation), Passage.thread_id.in_(sorted(ids)))
        .group_by(Passage.thread_id)
    )
    return {thread_id: count for thread_id, count in rows if thread_id is not None}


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
