"""Excerpts of a chat: whole messages, one part each.

A meeting's part runs over reading positions. A chat message has none: chats
are read by time, and a late message can move in between two others. So an
excerpt of a chat names each of its messages, and stays what was selected.
A range is what one thread (or what is outside every thread) says from one
message to another, by time.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple

from sqlalchemy import insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import id_lower_bound
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.excerpt import MAX_PARTS, STAMP_COLUMNS, Excerpt, ExcerptPart
from specivo.conversations.models.passage import STATE_LIVE, Passage
from specivo.conversations.services.excerpt_reads import ExcerptRef, by_ids
from specivo.conversations.services.file_messages import only_in_file
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _


class ChatMessage(NamedTuple):
    """A message as an excerpt names it, and its words."""

    id: uuid.UUID
    number: int
    text: str
    #: Known only from an export file somebody imported (``file_messages``).
    imported: bool
    #: Rises with every change of the words.
    lock_version: int


def _in(chat: Conversation) -> tuple[Any, Any]:
    return Passage.kind == chat.kind, Passage.conversation_id == chat.id


async def messages_by_number(session: AsyncSession, chat: Conversation, numbers: Collection[int]) -> list[ChatMessage]:
    """The messages *numbers* of the chat, by time."""
    rows = await session.execute(
        select(Passage.id, Passage.number, Passage.text, only_in_file(), Passage.lock_version)
        .where(*_in(chat), Passage.number.in_(numbers))
        .order_by(Passage.occurred_at, Passage.number)
    )
    return [ChatMessage(*row) for row in rows.tuples()]


async def message_range(
    session: AsyncSession, chat: Conversation, first: int, last: int | None = None
) -> list[ChatMessage]:
    """The messages from *first* to *last* of their thread, by time, but the deleted ones; *first* alone without *last*.

    404 for an unknown number; 422 for a deleted one at either end, for two threads, for a range that runs
    backwards and for more messages than an excerpt holds.
    """
    ends = {first, last if last is not None else first}
    rows = await session.execute(
        select(Passage.number, Passage.occurred_at, Passage.thread_id, Passage.state).where(
            *_in(chat), Passage.number.in_(ends)
        )
    )
    found = {row.number: row for row in rows}
    if len(found) < len(ends):
        raise NotFoundError(_("The conversation has no message with this number"))
    if any(row.state != STATE_LIVE for row in found.values()):
        raise ValidationError(_("The message was deleted"), field="last" if found[first].state == STATE_LIVE else None)
    start, end = found[first], found[max(ends - {first}, default=first)]
    place, until = (start.occurred_at, start.number), (end.occurred_at, end.number)
    if start.thread_id != end.thread_id or until < place:
        raise ValidationError(_("A range ends on a later message of the same thread"), field="last")
    stmt = (
        select(Passage.id, Passage.number, Passage.text, only_in_file(), Passage.lock_version)
        .where(
            *_in(chat),
            Passage.id >= id_lower_bound(start.occurred_at),
            Passage.thread_id == start.thread_id,
            Passage.state == STATE_LIVE,
            tuple_(Passage.occurred_at, Passage.number).between(tuple_(*place), tuple_(*until)),
        )
        .order_by(Passage.occurred_at, Passage.number)
        .limit(MAX_PARTS + 1)
    )
    messages = [ChatMessage(*row) for row in (await session.execute(stmt)).tuples()]
    if len(messages) > MAX_PARTS:
        raise AppError(
            code="excerpt_too_many_parts",
            message=_("A selection holds at most %(count)d messages.") % {"count": MAX_PARTS},
            status_code=422,
            field="last",
        )
    return messages


async def create(
    session: AsyncSession, chat: Conversation, messages: Sequence[ChatMessage], stamp: Mapping[str, Any]
) -> ExcerptRef:
    """One excerpt of *messages* (at most ``MAX_PARTS``, by time), stamped with core's provenance columns."""
    excerpt = Excerpt(conversation_id=chat.id, **{name: stamp[name] for name in STAMP_COLUMNS})
    session.add(excerpt)
    await session.flush()
    await session.execute(
        insert(ExcerptPart),
        [
            {
                "excerpt_id": excerpt.id,
                "conversation_id": chat.id,
                "position": position,
                "passage_id": message.id,
                "passage_number": message.number,
            }
            for position, message in enumerate(messages, start=1)
        ],
    )
    return (await by_ids(session, [excerpt.id]))[excerpt.id]
