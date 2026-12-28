"""Words of a chat copied into issues: which issues still hold words that were hidden or deleted in the chat.

An issue made from a request may repeat the client's messages, and is
recorded with their numbers (``quote_copies``). Hiding or deleting a message
changes no issue, so whoever does it is told which ones hold a copy
(:func:`redact`, :func:`delete`), under the chat's lock, which making an
issue takes too: no copy made meanwhile is missed. A message deleted at the
source has nobody to tell; :func:`copies_of_hidden` lists the copies of
everything hidden or deleted so far, for those who manage the chat.

The records outlive the message and hold its number, never its words. A copy
is listed as long as its issue exists: after an edit of the description the
issue's history still shows the words.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.schemas.chat_request import ChatMessageDeleteOut, ChatMessageRedactOut
from specivo.schemas.passage_link import QuoteCopiesOut
from specivo.services.quote_copies import copies_for

if TYPE_CHECKING:
    from specivo.conversations.schemas.transcript_review import PassageRedactIn
    from specivo.models.user import User


async def redact(
    session: AsyncSession, chat: conversations.Conversation, number: int, data: PassageRedactIn, actor: User
) -> ChatMessageRedactOut:
    """Hide text of message *number*, and list the issues holding a copy of the message."""
    done = await conversations.redact_message(session, chat, number, data, actor)
    return ChatMessageRedactOut(**dict(done), quote_copies=await copies_for(session, chat, [number], actor))


async def delete(
    session: AsyncSession, chat: conversations.Conversation, number: int, actor: User
) -> ChatMessageDeleteOut:
    """Delete message *number* for good, likewise; also for one that is deleted already."""
    await conversations.delete_message(session, chat, number, actor)
    return ChatMessageDeleteOut(quote_copies=await copies_for(session, chat, [number], actor))


async def copies_of_hidden(session: AsyncSession, chat: conversations.Conversation, reader: User) -> QuoteCopiesOut:
    """The issues holding a copy of any message that is hidden, in part or whole, or deleted, by whomever."""
    return await copies_for(session, chat, await conversations.hidden_numbers(session, chat), reader)
