"""The context pack's ``passages`` section: quotes of the meetings and chats about the root.

Each item is one passage link to the root (an issue or a wiki page): the
excerpt it cites, as ``conversation_quotes.quotes_for_item`` reads it for the
reader. That read keeps only meetings and chats the reader may open (their
one rule each, which binds an agent by its person too), so one the reader
may not open gives no item, no count and no ``omitted`` entry. The read's
window (``since``, ``until``, ``as_of``) bounds the meeting's start and the
making of a chat's link, as for the graph's edges.

An item:

- ``ref``: the excerpt's first passage (``meeting:ACME/12#p34``,
  ``chat:ACME/7#p34``); ``title`` the conversation's; ``status`` the
  transcript's (``verified`` or ``imported``; none for a chat); ``url`` the
  transcript at that passage (none for a chat); ``updated_at`` the meeting's
  start or the first message's time.
- ``excerpt``: that date, then every part in time order with
  ``[time speaker]`` before each passage and `` … `` between parts, cut to
  ``CONTEXT_PACK_EXCERPT_CHARS``.
- ``citation``: the ref (``meeting`` or ``conversation``) and that date, the excerpt's parts
  (``p34-p36, p40``), the first passage's speaker and time, ``verified``,
  ``span_dropped`` (a transcript edit changed the linked words, so the
  excerpt shows whole passages at that end), ``imported`` (a quoted message is
  known only from an export file; the excerpt says ``from a file`` at each).

Ranking: ``kind_weight`` 0.7 (a passage link; 0.8 for a quote of the chat the
issue was requested in) x the link's ``confidence`` x the transcript's
(verified 1.0, unverified 0.9; a chat's messages are as they were sent, 1.0, but
0.9 with one that only an imported export file has)
x ``recency`` of that date x hop 1. No similarity bonus: passages have no vectors.
"""

from __future__ import annotations

from datetime import UTC
from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.core.constants import (
    CONTEXT_PACK_EXCERPT_CHARS,
    CONTEXT_PACK_SECTION_MAX_ITEMS,
    CONTEXT_PACK_TRANSCRIPT_CONFIDENCE,
)
from specivo.models.passage_link import LINK_CREATED_FROM
from specivo.services import context_pack_score as scoring
from specivo.services.context_pack_model import PackItem
from specivo.services.entity_link_conversations import KIND_REQUESTED_IN
from specivo.services.entity_link_meetings import KIND_DISCUSSED_IN
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

if TYPE_CHECKING:
    from specivo.schemas.passage_link import ConversationQuoteOut, QuotePassageOut
    from specivo.services.context_pack_model import PackContext

#: Quotes read for one pack at most: the section lists fewer, the rest are ``omitted``.
QUOTES_READ = CONTEXT_PACK_SECTION_MAX_ITEMS * 4
TYPE_PASSAGE = "passage"


def _clock(ms: int | None) -> str:
    if ms is None:
        return ""
    seconds = max(0, ms) // 1000
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def _time_of(passage: QuotePassageOut, quote: ConversationQuoteOut) -> str:
    """A passage's place in the recording, or when a message was sent (UTC, with the day if it is another one)."""
    if passage.said_at is None:
        return _clock(passage.start_ms)
    sent = passage.said_at.astimezone(UTC)
    same_day = sent.date() == quote.at.astimezone(UTC).date()
    return f"{sent:%H:%M} UTC" if same_day else f"{sent:%Y-%m-%d %H:%M} UTC"


def passage_excerpt(quote: ConversationQuoteOut) -> str:
    """``2026-12-03: [00:12:05 Alex Kim] words … [00:20:01 Dana] more``, cut to the excerpt's length."""
    parts = []
    for part in quote.parts:
        pieces = []
        for passage in part.passages:
            head = " ".join(bit for bit in (_time_of(passage, quote), passage.speaker or "") if bit)
            head += "; from a file" if passage.imported else ""
            pieces.append(f"[{head}] {passage.text}" if head else passage.text)
        parts.append(" ".join(pieces))
    text = f"{quote.at.astimezone(UTC).date().isoformat()}: " + " … ".join(parts)
    cut, truncated = conversations.cut_quote(" ".join(text.split()), CONTEXT_PACK_EXCERPT_CHARS)
    return cut + (" …" if truncated or quote.truncated else "")


def _parts(quote: ConversationQuoteOut) -> str:
    return ", ".join(
        f"p{part.first}" if part.last is None or part.last == part.first else f"p{part.first}-p{part.last}"
        for part in quote.parts
    )


def _kind_of(quote: ConversationQuoteOut) -> str:
    """The graph's edge kind of the quote's link."""
    asked_for = quote.kind == "chat" and (quote.request is not None or quote.link_type == LINK_CREATED_FROM)
    return KIND_REQUESTED_IN if asked_for else KIND_DISCUSSED_IN


def passage_score(ctx: PackContext, quote: ConversationQuoteOut) -> float:
    """``kind_weight x confidence x transcript x recency`` (hop 1, no bonus)."""
    shape = {"origin": quote.provenance.origin, "confirmation": quote.provenance.confirmation}
    step = scoring.Step(_kind_of(quote), provenance=shape)
    doubtful = quote.verified is False or quote.imported
    transcript = CONTEXT_PACK_TRANSCRIPT_CONFIDENCE["unverified" if doubtful else "verified"]
    base = scoring.kind_weight(step) * scoring.confidence(step) * transcript
    return scoring.total(base * scoring.recency(quote.at, ctx.now) * scoring.hop_factor(1), None)


def _status(quote: ConversationQuoteOut) -> str | None:
    if quote.verified is None:
        return None
    return "verified" if quote.verified else "imported"


def _item(ctx: PackContext, quote: ConversationQuoteOut) -> PackItem:
    from specivo.services.context_pack_sections import line_tokens

    provenance: dict[str, Any] = {"origin": quote.provenance.origin, "confirmation": quote.provenance.confirmation}
    if quote.provenance.detail:
        provenance["detail"] = quote.provenance.detail
    kind = _kind_of(quote)
    first = quote.parts[0].passages[0]
    item = PackItem(
        ref=quote.anchor,
        type=TYPE_PASSAGE,
        title=quote.title,
        status=_status(quote),
        url=_url(quote),
        updated_at=quote.at,
        why=[
            f"{kind}:{quote.request or quote.link_type}" if kind == KIND_REQUESTED_IN else f"{kind}:{quote.link_type}"
        ],
        provenance=provenance,
        state=scoring.state([scoring.Step(kind, provenance=provenance)]),
        score=passage_score(ctx, quote),
        hop=1,
        excerpt=passage_excerpt(quote),
        citation={
            "meeting" if quote.kind == "meeting" else "conversation": quote.ref,
            "date": quote.at.isoformat(),
            "excerpt": _parts(quote),
            "speaker": quote.speaker,
            "time": _time_of(first, quote) or None,
            "verified": quote.verified,
            "span_dropped": quote.span_dropped_at is not None,
            "imported": quote.imported,
        },
    )
    item.tokens = line_tokens(item)
    return item


def _url(quote: ConversationQuoteOut) -> str | None:
    """The transcript at the passage, or the chat at the message."""
    from specivo.services.conversation_urls import chat_url_of_ref
    from specivo.services.entity_link_types import meeting_url

    if quote.kind != "meeting":
        return chat_url_of_ref(quote.anchor) or None
    key, number = quote.ref.removeprefix("meeting:").split("/", 1)
    return f"{meeting_url(key, int(number))}transcript/#p{quote.passage_number}"


async def collect(ctx: PackContext) -> list[PackItem]:
    """The quotes of the root (an issue or a page) the reader may see, best first; none for a decision."""
    from specivo.services.conversation_quotes import quotes_for_item

    if ctx.root[0] not in (ISSUE, WIKI_PAGE):
        return []
    quotes, _total = await quotes_for_item(
        ctx.session,
        (ctx.root[0], int(ctx.root[1])),
        ctx.user,
        limit=QUOTES_READ,
        max_chars=CONTEXT_PACK_EXCERPT_CHARS,
        window=ctx.window,
    )
    items = [_item(ctx, quote) for quote in quotes]
    items.sort(key=lambda item: scoring.order_key(item.score, item.ref))
    return items
