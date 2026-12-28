"""Chats for core's link graph and quotes: which ones a reader may open, their words, and who wrote in them.

Core asks by ids and keeps the joins with its own tables to itself. Every read
that names a chat applies the read rule (``access.visible_conversations_clause``)
in its own statement, so core never hears of a chat the reader may not open.
The others (by ids, the quotes, :func:`writers`) take ids the
caller has checked.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import and_, func, select, tuple_

from specivo.conversations import access
from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.excerpt import ExcerptPart
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.models.request import Request
from specivo.conversations.services.excerpt_reads import Quote, QuotePart, QuotePassage, cut_quote
from specivo.conversations.services.file_messages import only_in_file
from specivo.conversations.services.request_tracking import still_said
from specivo.core.sql_ids import id_in
from specivo.core.time_window import TimeWindow

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class ChatFacts:
    """What a graph node of a chat shows, and what it hangs on."""

    id: int
    project_id: int
    number: int
    title: str
    status: str
    client_id: int | None
    created_at: datetime
    last_message_at: datetime | None


class Writer(NamedTuple):
    """How many messages a user wrote in a chat, and when the latest was sent."""

    conversation_id: int
    user_id: int
    messages: int
    last_at: datetime


_FACTS = (
    Conversation.id,
    Conversation.project_id,
    Conversation.number,
    func.coalesce(Conversation.title, ""),
    Conversation.status,
    Conversation.client_id,
    Conversation.created_at,
    Conversation.last_message_at,
)


async def visible_chats(session: AsyncSession, reader: User, ids: Iterable[int]) -> dict[int, ChatFacts]:
    """The chats among the conversations *ids* that *reader* may open, by id."""
    wanted = set(ids)
    if not wanted:
        return {}
    opens = await access.visible_conversations_clause(session, reader, kinds=(KIND_CHAT,))
    rows = await session.execute(select(*_FACTS).where(id_in(Conversation.id, wanted), opens))
    return {row[0]: ChatFacts(*row) for row in rows.tuples()}


async def chats_by_ids(session: AsyncSession, ids: Iterable[int]) -> list[ChatFacts]:
    """The chats *ids*, which the caller knows the reader may open."""
    rows = await session.execute(
        select(*_FACTS).where(id_in(Conversation.id, set(ids)), Conversation.kind == KIND_CHAT)
    )
    return [ChatFacts(*row) for row in rows.tuples()]


async def visible_chats_of_clients(
    session: AsyncSession, reader: User, client_ids: Collection[int], project_ids: Collection[int]
) -> list[ChatFacts]:
    """The clients' chats in *project_ids* that *reader* may open, the newest first."""
    if not client_ids or not project_ids:
        return []
    opens = await access.visible_conversations_clause(session, reader, kinds=(KIND_CHAT,))
    rows = await session.execute(
        select(*_FACTS)
        .where(id_in(Conversation.client_id, client_ids), id_in(Conversation.project_id, project_ids), opens)
        .order_by(Conversation.id.desc())
    )
    return [ChatFacts(*row) for row in rows.tuples()]


async def visible_by_number(
    session: AsyncSession, reader: User, wanted: Collection[tuple[int, int]]
) -> dict[tuple[int, int], ChatFacts]:
    """The chats *wanted* (``(project id, number)``) that *reader* may open; one statement, whatever is hidden."""
    opens = await access.visible_conversations_clause(session, reader, kinds=(KIND_CHAT,))
    named = tuple_(Conversation.project_id, Conversation.number).in_(sorted(wanted))
    rows = await session.execute(select(*_FACTS).where(named, opens))
    return {(chat.project_id, chat.number): chat for chat in (ChatFacts(*row) for row in rows.tuples())}


async def project_ids(session: AsyncSession, ids: Iterable[int]) -> dict[int, int]:
    """The project of each conversation of *ids*, of any kind."""
    rows = await session.execute(select(Conversation.id, Conversation.project_id).where(id_in(Conversation.id, ids)))
    return dict(rows.tuples().all())


async def requests_with_issue(session: AsyncSession, pairs: Collection[tuple[int, int]]) -> dict[tuple[int, int], str]:
    """Which ``(conversation id, issue id)`` of *pairs* have a request that led to the issue, and its status."""
    if not pairs:
        return {}
    rows = await session.execute(
        select(Request.conversation_id, Request.issue_id, func.min(Request.status))
        .where(tuple_(Request.conversation_id, Request.issue_id).in_(sorted(pairs)))
        .group_by(Request.conversation_id, Request.issue_id)
    )
    return {(chat, issue): status for chat, issue, status in rows.tuples() if issue is not None}


async def issue_requests(session: AsyncSession, conversation_ids: Collection[int]) -> dict[tuple[int, int], str]:
    """Every ``(conversation id, issue id)`` in *conversation_ids* with a request behind it, and its status."""
    rows = await session.execute(
        select(Request.conversation_id, Request.issue_id, func.min(Request.status))
        .where(id_in(Request.conversation_id, conversation_ids), Request.issue_id.is_not(None))
        .group_by(Request.conversation_id, Request.issue_id)
    )
    return {(chat, issue): status for chat, issue, status in rows.tuples() if issue is not None}


async def message_quotes(
    session: AsyncSession, excerpt_ids: Iterable[int], max_chars: int
) -> dict[tuple[int, int], Quote]:
    """The words of the chat excerpts *excerpt_ids*, one part per message, cut to *max_chars* in all.

    By ``(conversation id, excerpt id)``: the caller checked the chat, so it asks for the words of that chat.

    The text as stored: a placeholder stands where words were hidden or the message was deleted.
    """
    wanted = set(excerpt_ids)
    if not wanted:
        return {}
    rows = await session.execute(
        select(
            ExcerptPart.conversation_id,
            ExcerptPart.excerpt_id,
            Passage.number,
            Passage.speaker_id,
            Passage.occurred_at,
            func.left(Passage.text, max_chars + 1).label("piece"),
            only_in_file().label("imported"),
        )
        .join(
            Passage,
            and_(
                Passage.kind == KIND_CHAT,
                Passage.id == ExcerptPart.passage_id,
                Passage.conversation_id == ExcerptPart.conversation_id,
            ),
        )
        .where(id_in(ExcerptPart.excerpt_id, wanted))
        .order_by(ExcerptPart.excerpt_id, ExcerptPart.position)
    )
    out: dict[tuple[int, int], Quote] = {}
    left: dict[tuple[int, int], int] = {}
    for row in rows:
        key = (row.conversation_id, row.excerpt_id)
        quote = out.setdefault(key, Quote(parts=[], truncated=False))
        budget = left.setdefault(key, max_chars)
        if budget <= 0:
            quote.truncated = True
            continue
        words, cut = cut_quote(row.piece, budget)
        quote.truncated = quote.truncated or cut
        left[key] = budget - len(words)
        said = QuotePassage(row.number, row.speaker_id, None, words, row.occurred_at, imported=row.imported)
        quote.parts.append(QuotePart(number=row.number, end_number=None, passages=[said]))
    return out


async def first_message_times(session: AsyncSession, excerpt_ids: Iterable[int]) -> dict[tuple[int, int], datetime]:
    """When the first message of each chat excerpt was sent, by ``(conversation id, excerpt id)``."""
    wanted = set(excerpt_ids)
    if not wanted:
        return {}
    rows = await session.execute(
        select(ExcerptPart.conversation_id, ExcerptPart.excerpt_id, Passage.occurred_at)
        .join(
            Passage,
            and_(
                Passage.kind == KIND_CHAT,
                Passage.id == ExcerptPart.passage_id,
                Passage.conversation_id == ExcerptPart.conversation_id,
            ),
        )
        .where(id_in(ExcerptPart.excerpt_id, wanted), ExcerptPart.position == 1)
    )
    return {(chat, excerpt): at for chat, excerpt, at in rows.tuples() if at is not None}


async def writers(
    session: AsyncSession,
    window: TimeWindow,
    *,
    conversation_ids: Collection[int] | None = None,
    user_ids: Collection[int] | None = None,
) -> list[Writer]:
    """Who wrote in the chats *conversation_ids*, or where the users *user_ids* wrote, inside *window*.

    Only speakers known to be users count, and only messages that are still there; no bots, and nothing that
    only an export file says.
    """
    given = [
        id_in(column, ids)
        for column, ids in ((Speaker.conversation_id, conversation_ids), (Speaker.user_id, user_ids))
        if ids is not None
    ]
    if not given or conversation_ids == set() or user_ids == set():
        return []
    rows = await session.execute(
        select(Speaker.conversation_id, Speaker.user_id, func.count(), func.max(Passage.occurred_at))
        .join(
            Passage,
            and_(Passage.speaker_id == Speaker.id, Passage.conversation_id == Speaker.conversation_id),
        )
        .where(
            Passage.kind == KIND_CHAT,
            Speaker.user_id.is_not(None),
            Speaker.is_bot.is_(False),
            window.clause(Passage.occurred_at),
            *still_said(),
            ~only_in_file(),  # a file does not prove that a user wrote
            *given,
        )
        .group_by(Speaker.conversation_id, Speaker.user_id)
    )
    return [Writer(chat, user, messages, at) for chat, user, messages, at in rows.tuples() if user is not None]
