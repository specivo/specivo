"""How an issue or a wiki page shows the quotes of the conversations linked to it. Formatting only, no reads.

:func:`quote_views` folds each quote to :data:`QUOTE_SHORT_CHARS` code points
with the rest behind "Show more". A passage of a meeting is named by its time
in the recording, which it plays from; a message of a chat by when it was sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo.services.conversation_urls import chat_url_of_ref
from specivo.services.passage_link_reads import cut_quote
from specivo.web.meeting_citation_view import provenance_label
from specivo.web.meeting_view import clock

if TYPE_CHECKING:
    from datetime import datetime

    from specivo.schemas.passage_link import ConversationQuoteOut, QuotePartOut

#: The words a quote shows before "Show more".
QUOTE_SHORT_CHARS = 600
#: The words the block reads of each quote; past them the quote links to the conversation.
QUOTE_FULL_CHARS = 6000


@dataclass(frozen=True, slots=True)
class QuoteLine:
    """One passage or message of a quote."""

    number: int
    speaker: str
    #: The speaker is shown where it changes.
    show_speaker: bool
    #: Its time in the recording; "" for a message of a chat, which has ``said_at``.
    time: str
    said_at: datetime | None
    text: str
    imported: bool
    url: str


@dataclass(frozen=True, slots=True)
class QuoteView:
    """One quote of the block: the short form, and the full one when the short form was cut."""

    quote: ConversationQuoteOut
    url: str
    short: list[list[QuoteLine]]
    full: list[list[QuoteLine]]
    folded: bool
    provenance: str


def _fold(parts: list[QuotePartOut], limit: int) -> tuple[list[QuotePartOut], bool]:
    """*parts* cut to *limit* code points of words in reading order, and whether anything was left out."""
    left = limit
    out: list[QuotePartOut] = []
    folded = False
    for part in parts:
        if left <= 0:
            folded = True
            break
        passages = []
        for passage in part.passages:
            if left <= 0:
                folded = True
                break
            words, cut = cut_quote(passage.text, left)
            folded = folded or cut
            left -= len(words)
            passages.append(passage.model_copy(update={"text": words}))
        if passages:
            out.append(part.model_copy(update={"passages": passages}))
    return out, folded


def _lines(quote: ConversationQuoteOut, parts: list[QuotePartOut]) -> list[list[QuoteLine]]:
    from_chat = quote.kind == "chat"
    previous: str | None = None
    out: list[list[QuoteLine]] = []
    for part in parts:
        lines = []
        for passage in part.passages:
            speaker = passage.speaker or ""
            lines.append(
                QuoteLine(
                    number=passage.number,
                    speaker=speaker,
                    show_speaker=bool(speaker) and speaker != previous,
                    time=clock(passage.start_ms),
                    said_at=passage.said_at,
                    text=passage.text,
                    imported=passage.imported,
                    url=_place(quote, passage.number, play=True),
                )
            )
            previous = speaker
        if from_chat and out:  # a run of messages, each with its own time: no gap to mark
            out[0].extend(lines)
            continue
        if not from_chat:
            # The next part starts after a gap: its speaker is named again.
            previous = None
        out.append(lines)
    return out


def _place(quote: ConversationQuoteOut, number: int, *, play: bool = False) -> str:
    """The page of the conversation at passage *number*; *play*: a meeting's recording starts there."""
    if quote.kind == "chat":
        return chat_url_of_ref(f"{quote.ref}#p{number}")
    key, _slash, meeting = quote.ref.removeprefix("meeting:").partition("/")
    return f"/projects/{key}/meetings/{meeting.partition('#')[0]}/{'?play=1' if play else ''}#p{number}"


def quote_views(quotes: list[ConversationQuoteOut]) -> list[QuoteView]:
    """The block's quotes, each folded to :data:`QUOTE_SHORT_CHARS`."""
    views = []
    for quote in quotes:
        short, folded = _fold(quote.parts, QUOTE_SHORT_CHARS)
        views.append(
            QuoteView(
                quote=quote,
                url=_place(quote, quote.passage_number),
                short=_lines(quote, short),
                full=_lines(quote, quote.parts) if folded else [],
                folded=folded,
                provenance=provenance_label(quote.provenance),
            )
        )
    return views
