"""The quotes an issue or a wiki page shows from every kind of conversation: meetings and chats together.

:func:`quotes_for_item` answers for one reader, newest conversation first: a
meeting's quote stands at the meeting's start, a chat's at its first quoted
message. The meetings' part is ``passage_link_reads`` (their read rule, their
order); a chat's is read here: the chats linked to the item are asked of the
conversations package, which returns only those the reader may open, and only
their links count. So a quote of a hidden meeting or chat is never loaded,
counted or hinted at. The caller has checked that the reader may see the item.

The words are the stored ones: a placeholder stands where a message was
redacted or deleted. A chat has no page yet, so its quotes carry a ref and an
anchor but no URL, and attachments of a message are not mentioned.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core.sql_ids import id_in
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.schemas.passage_link import ConversationQuoteOut, MeetingQuoteOut
from specivo.services import passage_link_reads as links
from specivo.services.entity_link_conversation_type import chat_ref
from specivo.services.entity_link_types import ISSUE

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.core.time_window import TimeWindow
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class _ChatQuote:
    """A link to a chat the reader may open, its chat, and when the first quoted message was sent."""

    link: PassageLink
    chat: conversations.chat_graph.ChatFacts
    at: datetime


async def quotes_for_item(
    session: AsyncSession,
    item: tuple[str, int],
    reader: User,
    *,
    offset: int = 0,
    limit: int = 50,
    max_chars: int = links.QUOTE_MAX_CHARS,
    window: TimeWindow | None = None,
) -> tuple[list[ConversationQuoteOut], int]:
    """A page of the quotes of *item* that *reader* may see, and how many there are; see the module docstring.

    *window* keeps the meetings that started inside it and the chat links made inside it, as on the link graph.
    """
    end = offset + limit
    meeting_rows, meeting_total = await links.quote_rows(session, item, reader, limit=end, window=window)
    chat_quotes = await _chat_quotes(session, item, reader, window)
    merged = [(row.meeting_starts_at, row) for row in meeting_rows] + [(quote.at, quote) for quote in chat_quotes]
    # Stable: each source keeps its own order among quotes of the same time.
    merged.sort(key=lambda entry: entry[0], reverse=True)
    page = [entry for _at, entry in merged[offset:end]]
    from_chats = [entry for entry in page if isinstance(entry, _ChatQuote)]
    from_meetings = [entry for entry in page if not isinstance(entry, _ChatQuote)]
    shown = {
        quote.link_id: _of_meeting(quote)
        for quote in await links.quotes_of_rows(session, reader, from_meetings, max_chars)
    }
    shown |= await _of_chats(session, reader, from_chats, max_chars)
    ids = [entry.link.id if isinstance(entry, _ChatQuote) else entry.link_id for entry in page]
    return [shown[link_id] for link_id in ids if link_id in shown], meeting_total + len(chat_quotes)


async def _chat_quotes(
    session: AsyncSession, item: tuple[str, int], reader: User, window: TimeWindow | None
) -> list[_ChatQuote]:
    """The links of *item* to chats the reader may open, the newest first."""
    target = PassageLink.target_issue_id if item[0] == ISSUE else PassageLink.target_wiki_page_id
    stmt = select(PassageLink).where(target == item[1], PassageLink.rejected_at.is_(None))
    if window is not None:
        stmt = stmt.where(window.clause(PassageLink.created_at))
    found = list(await session.scalars(stmt))
    chats = await conversations.chat_graph.visible_chats(session, reader, {link.conversation_id for link in found})
    found = [link for link in found if link.conversation_id in chats]
    times = await conversations.chat_graph.first_message_times(session, {link.excerpt_id for link in found})
    quotes = [
        _ChatQuote(link, chats[link.conversation_id], at)
        for link in found
        if (at := times.get((link.conversation_id, link.excerpt_id))) is not None
    ]
    return sorted(quotes, key=lambda quote: (quote.at, quote.link.id), reverse=True)


async def _of_chats(
    session: AsyncSession, reader: User, quotes: list[_ChatQuote], max_chars: int
) -> dict[int, ConversationQuoteOut]:
    """The chat quotes with their words, speakers, provenance and request, by link id."""
    if not quotes:
        return {}
    words = await conversations.chat_graph.message_quotes(session, {q.link.excerpt_id for q in quotes}, max_chars)
    quotes = [
        quote
        for quote in quotes
        if (said := words.get((quote.chat.id, quote.link.excerpt_id))) is not None and said.parts
    ]
    names = await conversations.names_of_speakers(session, reader, links.speaker_ids(words.values()))
    proven = await links.provenance_out(session, reader, [quote.link for quote in quotes])
    rows = await session.execute(
        select(Project.id, Project.key).where(id_in(Project.id, {quote.chat.project_id for quote in quotes}))
    )
    keys = dict(rows.tuples().all())
    requests = await conversations.chat_graph.requests_with_issue(
        session,
        {(q.chat.id, q.link.target_issue_id) for q in quotes if q.link.target_issue_id is not None},
    )
    return {
        quote.link.id: _of_chat(
            quote,
            words[quote.chat.id, quote.link.excerpt_id],
            keys[quote.chat.project_id],
            names,
            provenance=proven[quote.link.id],
            request=requests.get((quote.chat.id, quote.link.target_issue_id or 0)),
        )
        for quote in quotes
    }


def _of_chat(
    quote: _ChatQuote, words: conversations.ExcerptQuote, key: str, names: dict[int, str], **more: Any
) -> ConversationQuoteOut:
    chat, link = quote.chat, quote.link
    parts = links.parts_of(words, names)
    first = parts[0].passages[0]
    return ConversationQuoteOut(
        kind="chat",
        ref=chat_ref(key, chat.number),
        title=chat.title,
        at=quote.at,
        link_id=link.id,
        link_type=cast("Any", link.link_type),
        excerpt_id=link.excerpt_id,
        passage_number=first.number,
        anchor=chat_ref(key, chat.number, first.number),
        speaker=first.speaker,
        parts=parts,
        text=links.quote_text(words),
        truncated=words.truncated,
        imported=any(p.imported for part in parts for p in part.passages),
        **more,
    )


def _of_meeting(quote: MeetingQuoteOut) -> ConversationQuoteOut:
    return ConversationQuoteOut(
        kind="meeting",
        ref=quote.meeting_ref,
        title=quote.meeting_title,
        at=quote.meeting_starts_at,
        **_shared(quote),
    )


def _shared(quote: MeetingQuoteOut) -> dict[str, Any]:
    """What a meeting's quote says in the same words as any other."""
    names = MeetingQuoteOut.model_fields.keys() & ConversationQuoteOut.model_fields.keys()
    return {name: getattr(quote, name) for name in names}
