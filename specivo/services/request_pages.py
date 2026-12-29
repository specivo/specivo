"""What the pages of client requests read beyond one call of the conversations facade.

A request itself holds no words of its chat. The pages show how it begins
(:func:`rows_of`), its dialogs all of its messages (:func:`read_request`), and
the "who takes care of it" field people who may open the chat
(:func:`assignee_choices`). A chat's page also shows what an agent or the
project's model suggested about its requests (:func:`suggestions_of`).

The caller has checked that the reader may open the chats.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select

from specivo.conversations import api as conversations
from specivo.conversations.schemas.request import RequestOut, SuggestionOut
from specivo.core.sql_ids import id_in
from specivo.models.user import User
from specivo.services import nameable_users
from specivo.services.ai_provider_service import AiProviderService
from specivo.services.link_suggestion_policy import active_model_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_lists = conversations.chat_request_list

#: Messages of a request its dialogs show, and of a suggestion.
SHOWN_MESSAGES = 5
#: How far the messages of a request are counted: it can grow without end.
COUNTED_MESSAGES = 1000
#: The most requests a chat's page marks.
MARKED_MAX = 200


@dataclass(frozen=True, slots=True)
class RequestRow:
    """A request and the first message of it; "" when that is gone."""

    request: RequestOut
    words: str
    from_file: bool


async def rows_of(session: AsyncSession, requests: Sequence[RequestOut]) -> list[RequestRow]:
    words = await _lists.first_words(session, [r.id for r in requests])
    nothing = _lists.FirstWords("", imported=False)
    found = [(request, words.get(request.id, nothing)) for request in requests]
    return [RequestRow(request, first.text, first.imported) for request, first in found]


async def waiting_rows(
    session: AsyncSession, chat: conversations.Conversation, reader: User, numbers: Sequence[int] | None = None
) -> list[RequestRow]:
    """The requests of the chat that still need an answer or an issue, by time; of *numbers* that begin there."""
    return await rows_of(session, await _lists.waiting_in(session, chat, reader, MARKED_MAX, numbers))


@dataclass(frozen=True, slots=True)
class OpenRequest:
    """A request with its first :data:`SHOWN_MESSAGES` messages; ``more``: how many follow, counted up to
    :data:`COUNTED_MESSAGES` messages."""

    request: RequestOut
    messages: list[conversations.chat_excerpts.ChatMessage]
    more: int


async def read_request(
    session: AsyncSession, chat: conversations.Conversation, request_id: int, reader: User
) -> OpenRequest:
    """404 for a request that is not one of *chat*."""
    request = await conversations.chat_requests.get(session, chat, request_id)
    messages, count = await _lists.messages_of(session, chat, request_id, SHOWN_MESSAGES, COUNTED_MESSAGES)
    shown = await _lists.item_out(session, reader, request, chat)
    return OpenRequest(shown, messages, count - len(messages))


async def assignee_choices(
    session: AsyncSession, chat: conversations.Conversation, actor: User, q: str, offset: int, limit: int
) -> list[User]:
    """Who can take care of a request of the chat, by name: who may open it, of those *actor* may name."""
    readers = await conversations.chat_reminders.readers(session, chat)
    usable = await nameable_users.usable_by_viewers(session, actor, set(readers))
    stmt = select(User).where(id_in(User.id, usable), User.status == "active")
    if q.strip():
        words = q.strip()
        stmt = stmt.where(
            or_(User.login.icontains(words, autoescape=True), User.display_name.icontains(words, autoescape=True))
        )
    name = func.lower(func.coalesce(func.nullif(User.display_name, ""), User.login))
    return list(await session.scalars(stmt.order_by(name, User.id).offset(offset).limit(limit)))


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SuggestionRow:
    suggestion: SuggestionOut
    messages: list[conversations.chat_excerpts.ChatMessage]


@dataclass(frozen=True, slots=True)
class Suggestions:
    """What was suggested about the chat's requests and waits for a decision.

    ``can_ask``: the project has a model of its own that can be asked. ``offered``: whether anything
    about suggestions belongs on the page: without a provider, an embedding model and a suggestion
    nothing does.
    """

    rows: list[SuggestionRow]
    can_ask: bool
    offered: bool


async def suggestions_of(session: AsyncSession, chat: conversations.Conversation, reader: User) -> Suggestions:
    standing = await conversations.request_suggestions.standing(session, chat)
    shown = await _lists.suggestions_out(session, reader, chat, standing)
    numbers = {n for s in shown for n in s.passage_numbers[:SHOWN_MESSAGES]}
    found = await conversations.chat_excerpts.messages_by_number(session, chat, numbers) if numbers else []
    messages = {m.number: m for m in found}
    rows = [SuggestionRow(s, [messages[n] for n in s.passage_numbers[:SHOWN_MESSAGES] if n in messages]) for s in shown]
    can_ask = await AiProviderService().get(session, chat.project_id) is not None
    offered = can_ask or bool(rows) or await active_model_id(session) is not None
    return Suggestions(rows, can_ask, offered)
