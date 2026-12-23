"""The context pack's ``passages`` section: quotes of the meetings that discussed the root.

Each item is one passage link to the root (an issue or a wiki page): the
excerpt it cites, as ``passage_link_reads.quotes_for`` reads it for the
reader. That read keeps, in SQL, only meetings the reader may open (the
meetings' one rule, which binds an agent by its person too), so a meeting
the reader may not open gives no item, no count and no ``omitted`` entry.
The read's window bounds the meeting's start (``since``, ``until``,
``as_of``), as for the graph's ``discussed_in`` edges.

An item:

- ``ref``: the excerpt's first passage (``meeting:ACME/12#p34``); ``title``
  the meeting's; ``status`` the transcript's (``verified`` or ``imported``);
  ``url`` the transcript at that passage; ``updated_at`` the meeting's start.
- ``excerpt``: the meeting's date, then every part in time order with
  ``[time speaker]`` before each passage and `` … `` between parts, cut to
  ``CONTEXT_PACK_EXCERPT_CHARS``.
- ``citation``: the meeting's ref and start, the excerpt's parts
  (``p34-p36, p40``), the first passage's speaker and time, ``verified``,
  ``span_dropped`` (a transcript edit changed the linked words, so the
  excerpt shows whole passages at that end).

Ranking: ``kind_weight`` 0.7 (a passage link) x the link's ``confidence`` x
the transcript's (verified 1.0, unverified 0.9) x ``recency`` of the
meeting's start x hop 1. No similarity bonus: passages have no vectors.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.core.constants import (
    CONTEXT_PACK_EXCERPT_CHARS,
    CONTEXT_PACK_KIND_WEIGHTS,
    CONTEXT_PACK_SECTION_MAX_ITEMS,
    CONTEXT_PACK_TRANSCRIPT_CONFIDENCE,
)
from specivo.services import context_pack_score as scoring
from specivo.services.context_pack_model import PackItem
from specivo.services.entity_link_meetings import KIND_DISCUSSED_IN
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

if TYPE_CHECKING:
    from specivo.schemas.passage_link import MeetingQuoteOut
    from specivo.services.context_pack_model import PackContext

#: Quotes read for one pack at most: the section lists fewer, the rest are ``omitted``.
QUOTES_READ = CONTEXT_PACK_SECTION_MAX_ITEMS * 4
TYPE_PASSAGE = "passage"


def _clock(ms: int | None) -> str:
    if ms is None:
        return ""
    seconds = max(0, ms) // 1000
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def passage_excerpt(quote: MeetingQuoteOut) -> str:
    """``2026-12-03: [00:12:05 Alex Kim] words … [00:20:01 Dana] more``, cut to the excerpt's length."""
    parts = []
    for part in quote.parts:
        pieces = []
        for passage in part.passages:
            head = " ".join(bit for bit in (_clock(passage.start_ms), passage.speaker or "") if bit)
            pieces.append(f"[{head}] {passage.text}" if head else passage.text)
        parts.append(" ".join(pieces))
    text = f"{quote.meeting_starts_at.date().isoformat()}: " + " … ".join(parts)
    cut, truncated = conversations.cut_quote(" ".join(text.split()), CONTEXT_PACK_EXCERPT_CHARS)
    return cut + (" …" if truncated or quote.truncated else "")


def _parts(quote: MeetingQuoteOut) -> str:
    return ", ".join(
        f"p{part.first}" if part.last is None or part.last == part.first else f"p{part.first}-p{part.last}"
        for part in quote.parts
    )


def passage_score(ctx: PackContext, quote: MeetingQuoteOut) -> float:
    """``0.7 x confidence x transcript x recency`` (hop 1, no bonus)."""
    shape = {"origin": quote.provenance.origin, "confirmation": quote.provenance.confirmation}
    trust = scoring.confidence(scoring.Step(KIND_DISCUSSED_IN, provenance=shape))
    transcript = CONTEXT_PACK_TRANSCRIPT_CONFIDENCE["verified" if quote.verified else "unverified"]
    base = CONTEXT_PACK_KIND_WEIGHTS["passage"] * trust * transcript
    return scoring.total(base * scoring.recency(quote.meeting_starts_at, ctx.now) * scoring.hop_factor(1), None)


def _item(ctx: PackContext, quote: MeetingQuoteOut) -> PackItem:
    from specivo.services.context_pack_sections import line_tokens

    provenance: dict[str, Any] = {"origin": quote.provenance.origin, "confirmation": quote.provenance.confirmation}
    if quote.provenance.detail:
        provenance["detail"] = quote.provenance.detail
    item = PackItem(
        ref=quote.anchor,
        type=TYPE_PASSAGE,
        title=quote.meeting_title,
        status="verified" if quote.verified else "imported",
        url=_url(quote),
        updated_at=quote.meeting_starts_at,
        why=[f"{KIND_DISCUSSED_IN}:{quote.link_type}"],
        provenance=provenance,
        state=scoring.state([scoring.Step(KIND_DISCUSSED_IN, provenance=provenance)]),
        score=passage_score(ctx, quote),
        hop=1,
        excerpt=passage_excerpt(quote),
        citation={
            "meeting": quote.meeting_ref,
            "date": quote.meeting_starts_at.isoformat(),
            "excerpt": _parts(quote),
            "speaker": quote.speaker,
            "time": _clock(quote.start_ms) or None,
            "verified": quote.verified,
            "span_dropped": quote.span_dropped_at is not None,
        },
    )
    item.tokens = line_tokens(item)
    return item


def _url(quote: MeetingQuoteOut) -> str:
    from specivo.services.entity_link_types import meeting_url

    key, number = quote.meeting_ref.removeprefix("meeting:").split("/", 1)
    return f"{meeting_url(key, int(number))}transcript/#p{quote.passage_number}"


async def collect(ctx: PackContext) -> list[PackItem]:
    """The quotes of the root (an issue or a page) the reader may see, best first; none for a decision."""
    from specivo.services.passage_link_reads import quotes_for

    if ctx.root[0] not in (ISSUE, WIKI_PAGE):
        return []
    quotes, _total = await quotes_for(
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
