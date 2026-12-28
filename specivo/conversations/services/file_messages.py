"""Messages that are known only from an export file somebody imported.

Whoever brings the file can have written it, so until the source has sent such
a message too it is shown as what it is and decides nothing: no request, no
membership, no mapping to a user, no count of who wrote. The mark is
``message_keys.imported``; it goes when the source sends the message
(:mod:`~specivo.conversations.services.ingest_messages`), and stays on one that
was put aside for the source's own.

Every reader of a message's words says so: the message list, quotes
(:mod:`~specivo.conversations.services.graph_reads`), search hits, and the
hidden words an administrator reads.
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import ColumnElement, any_, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_CHAT, Conversation, MessageKey
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.models.search import PassageChunk


def only_in_file(*where: ColumnElement[bool]) -> ColumnElement[bool]:
    """Over passages: no source has sent the message, and *where* holds for its key."""
    return exists(
        select(MessageKey.external_id).where(
            MessageKey.conversation_id == Passage.conversation_id,
            MessageKey.external_id == Passage.external_id,
            MessageKey.imported,
            *where,
        )
    )


def wrote_themselves() -> ColumnElement[bool]:
    """Over speakers of chats: the source has sent a message of theirs."""
    return exists(
        select(Passage.id).where(Passage.kind == KIND_CHAT, Passage.speaker_id == Speaker.id, ~only_in_file())
    )


def in_chunk() -> ColumnElement[bool]:
    """Over ``passage_chunks``: at least one message of the turn is known only from a file."""
    return exists(
        select(Passage.id)
        .join(
            MessageKey,
            (MessageKey.conversation_id == Passage.conversation_id) & (MessageKey.external_id == Passage.external_id),
        )
        .where(
            Passage.kind == PassageChunk.kind,
            Passage.id == any_(PassageChunk.passage_ids),
            MessageKey.imported,
        )
    )


async def mark(session: AsyncSession, conversation: Conversation, number: int) -> bool:
    """A person says that message *number* asks for something; whether that is new, of one a file brought."""
    marked = await session.scalars(
        update(MessageKey)
        .where(
            MessageKey.conversation_id == conversation.id,
            MessageKey.number == number,
            MessageKey.imported,
            ~MessageKey.marked,
        )
        .values(marked=True)
        .returning(MessageKey.number)
        .execution_options(synchronize_session=False)
    )
    return marked.first() is not None


async def marked_in(session: AsyncSession, conversation_ids: Collection[int]) -> set[tuple[int, int]]:
    """The chat and number of each message a person marked (:func:`mark`) and no source has sent."""
    rows = await session.execute(
        select(MessageKey.conversation_id, MessageKey.number).where(
            MessageKey.conversation_id.in_(conversation_ids), MessageKey.marked, MessageKey.imported
        )
    )
    return {(chat, number) for chat, number in rows.tuples() if number is not None}


async def numbers_of(session: AsyncSession, conversation: Conversation, numbers: Collection[int]) -> set[int]:
    """Those of the messages *numbers* that are known only from a file."""
    if not numbers:
        return set()
    found = await session.scalars(
        select(Passage.number).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            Passage.number.in_(numbers),
            only_in_file(),
        )
    )
    return set(found)
