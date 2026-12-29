"""Excerpts read back: their parts (:class:`ExcerptRef`), where they live, and their words for a quote.

Plain values only, never rows; who may read is the caller's rule
(``conversations.services.excerpts`` writes them). :func:`order_columns` is the
one statement that joins a core subquery (passage links) to the parts and
passages, tagged ``passage_link_order`` on the cross-schema allow-list.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.conversations.models.passage import Passage
from specivo.conversations.services.transcript_text import BadSplitPointError, safe_split_point
from specivo.core.sql_ids import id_in, values_in


@dataclass(frozen=True, slots=True)
class PartRef:
    """One stored part, as core reads it."""

    position: int
    passage_id: uuid.UUID
    number: int
    end_passage_id: uuid.UUID | None
    end_number: int | None
    span_start: int | None
    span_end: int | None
    span_dropped_at: datetime | None


@dataclass(frozen=True, slots=True)
class ExcerptRef:
    """One excerpt, as core reads it: its parts in time order and who made it."""

    id: int
    conversation_id: int
    title: str | None
    parts: tuple[PartRef, ...]
    origin: str
    origin_detail: str | None
    created_by_id: int | None
    created_on_behalf_of_id: int | None
    created_via_api_key_id: int | None
    created_at: datetime
    updated_at: datetime

    @property
    def first_passage_id(self) -> uuid.UUID | None:
        return self.parts[0].passage_id if self.parts else None


@dataclass(frozen=True, slots=True)
class QuotePassage:
    """The words of one passage of a quoted part (its offsets applied), with who said them and when."""

    number: int
    speaker_id: int | None
    start_ms: int | None
    text: str
    # A chat message: when it was sent.
    said_at: datetime | None = None
    # Known only from an export file somebody imported (``file_messages``).
    imported: bool = False


@dataclass(slots=True)
class QuotePart:
    """One part of a quote: its passages in reading order.

    ``span_dropped_at``: when a transcript edit, split or merge gave up an
    offset of the part, so it quotes the whole passage at that end.
    """

    number: int
    end_number: int | None
    passages: list[QuotePassage] = field(default_factory=list)
    span_dropped_at: datetime | None = None


@dataclass(slots=True)
class Quote:
    """An excerpt's words for a quote, cut to a budget of code points over all its parts (``truncated``).

    ``span_dropped_at`` is the latest drop of an offset among all the
    excerpt's parts, also those the budget left without words.
    """

    parts: list[QuotePart]
    truncated: bool
    span_dropped_at: datetime | None = None


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _part_ref(row: ExcerptPart) -> PartRef:
    return PartRef(
        position=row.position,
        passage_id=row.passage_id,
        number=row.passage_number,
        end_passage_id=row.end_passage_id,
        end_number=row.end_passage_number,
        span_start=row.span_start,
        span_end=row.span_end,
        span_dropped_at=row.span_dropped_at,
    )


async def by_ids(session: AsyncSession, ids: Iterable[int]) -> dict[int, ExcerptRef]:
    """The excerpts of *ids* that exist, with their parts in order; two statements."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    excerpts = list(
        (
            await session.execute(
                select(Excerpt).where(id_in(Excerpt.id, wanted)).execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not excerpts:
        return {}
    parts: dict[int, list[PartRef]] = {e.id: [] for e in excerpts}
    rows = await session.execute(
        select(ExcerptPart)
        .where(id_in(ExcerptPart.excerpt_id, list(parts)))
        .order_by(ExcerptPart.excerpt_id, ExcerptPart.position)
        .execution_options(populate_existing=True)
    )
    for row in rows.scalars():
        parts[row.excerpt_id].append(_part_ref(row))
    return {
        e.id: ExcerptRef(
            id=e.id,
            conversation_id=e.conversation_id,
            title=e.title,
            parts=tuple(parts[e.id]),
            origin=e.origin,
            origin_detail=e.origin_detail,
            created_by_id=e.created_by_id,
            created_on_behalf_of_id=e.created_on_behalf_of_id,
            created_via_api_key_id=e.created_via_api_key_id,
            created_at=e.created_at,
            updated_at=e.updated_at,
        )
        for e in excerpts
    }


def _first_part_position() -> Any:
    """``(excerpt id, reading position of its first passage)`` rows; an excerpt whose first passage is gone has none."""
    first = aliased(Passage)
    return (
        select(ExcerptPart.excerpt_id, first.position.label("first_position"))
        .join(
            first,
            and_(first.id == ExcerptPart.passage_id, first.conversation_id == ExcerptPart.conversation_id),
        )
        .where(ExcerptPart.position == 1)
    )


async def of_conversation(
    session: AsyncSession, conversation_id: int, *, offset: int, limit: int, exclude: Iterable[int] = ()
) -> tuple[list[ExcerptRef], int]:
    """A page of the conversation's excerpts but *exclude*, in reading order of their first passage, and how many."""
    stmt = _first_part_position().where(ExcerptPart.conversation_id == conversation_id)
    left_out = sorted(set(exclude))
    if left_out:
        stmt = stmt.where(ExcerptPart.excerpt_id.not_in(left_out))
    order = stmt.subquery("order")
    total = int(await session.scalar(select(func.count()).select_from(order)) or 0)
    if total == 0:
        return [], 0
    ids = list(
        (
            await session.execute(
                select(order.c.excerpt_id)
                .order_by(order.c.first_position, order.c.excerpt_id)
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
    )
    found = await by_ids(session, ids)
    return [found[i] for i in ids if i in found], total


async def homes(session: AsyncSession, ids: Iterable[int]) -> dict[int, int]:
    """The conversation of each excerpt of *ids* that exists."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(Excerpt.id, Excerpt.conversation_id).where(Excerpt.id.in_(wanted)))
    return {int(eid): int(cid) for eid, cid in rows.all()}


async def ids_of_conversation(session: AsyncSession, conversation_id: int) -> list[int]:
    return list((await session.execute(select(Excerpt.id).where(Excerpt.conversation_id == conversation_id))).scalars())


async def ids_ending_on(session: AsyncSession, passage_ids: Iterable[uuid.UUID]) -> set[int]:
    """The excerpts with a part that starts or ends on one of *passage_ids*."""
    wanted = sorted(set(passage_ids))
    if not wanted:
        return set()
    rows = await session.scalars(
        select(ExcerptPart.excerpt_id)
        .where(or_(values_in(ExcerptPart.passage_id, wanted), values_in(ExcerptPart.end_passage_id, wanted)))
        .distinct()
    )
    return set(rows)


async def ids_covering(session: AsyncSession, conversation_id: int, kind: str, number: int) -> set[int]:
    """The excerpts of the conversation with a part that takes in passage *number* (at an end or inside a range)."""
    here = await session.scalar(
        select(Passage.position).where(
            Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.number == number
        )
    )
    if here is None:
        return set()
    start, end = aliased(Passage), aliased(Passage)
    rows = await session.scalars(
        select(ExcerptPart.excerpt_id)
        .join(start, and_(start.id == ExcerptPart.passage_id, start.conversation_id == ExcerptPart.conversation_id))
        .outerjoin(end, and_(end.id == ExcerptPart.end_passage_id, end.conversation_id == ExcerptPart.conversation_id))
        .where(
            ExcerptPart.conversation_id == conversation_id,
            start.position <= here,
            func.coalesce(end.position, start.position) >= here,
        )
        .distinct()
    )
    return set(rows)


async def ids_of_passages(session: AsyncSession, conversation_id: int, numbers: Iterable[int]) -> set[int]:
    """The excerpts of the conversation with a part that starts or ends on one of the passages *numbers*."""
    wanted = sorted(set(numbers))
    if not wanted:
        return set()
    rows = await session.scalars(
        select(ExcerptPart.excerpt_id)
        .where(
            ExcerptPart.conversation_id == conversation_id,
            or_(ExcerptPart.passage_number.in_(wanted), ExcerptPart.end_passage_number.in_(wanted)),
        )
        .distinct()
    )
    return set(rows)


async def part_positions(session: AsyncSession, ids: Iterable[int]) -> dict[int, list[tuple[int, int]]]:
    """The reading positions each part of the excerpts *ids* runs over: ``[(first, last), ...]`` in part order.

    A part whose first passage is gone has no row. A transcript view uses it
    to tell which of its passages an excerpt takes in, inside a range too.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    start, end = aliased(Passage), aliased(Passage)
    rows = await session.execute(
        select(ExcerptPart.excerpt_id, start.position, end.position)
        .join(start, and_(start.id == ExcerptPart.passage_id, start.conversation_id == ExcerptPart.conversation_id))
        .outerjoin(end, and_(end.id == ExcerptPart.end_passage_id, end.conversation_id == ExcerptPart.conversation_id))
        .where(id_in(ExcerptPart.excerpt_id, wanted))
        .order_by(ExcerptPart.excerpt_id, ExcerptPart.position)
    )
    out: dict[int, list[tuple[int, int]]] = {}
    for excerpt_id, first, last in rows.all():
        if first is None:
            continue
        out.setdefault(int(excerpt_id), []).append((int(first), int(last if last is not None else first)))
    return out


def order_columns(links: Any) -> Any:
    """*links* (a core subquery with ``excerpt_id`` and ``conversation_id``) with ``excerpt_position``.

    ``excerpt_position`` is the reading position of the excerpt's first
    passage. A link whose excerpt or first passage is gone, or whose excerpt
    is of another conversation than the link (drift), is left out. The allowed
    join ``passage_link_order``; the caller orders, pages and counts.
    """
    from specivo.conversations.cross_schema_allowlist import comment

    first = aliased(Passage)
    return (
        select(links, first.position.label("excerpt_position"))
        .prefix_with(comment("passage_link_order"))
        .join(
            ExcerptPart,
            and_(
                ExcerptPart.excerpt_id == links.c.excerpt_id,
                ExcerptPart.conversation_id == links.c.conversation_id,
                ExcerptPart.position == 1,
            ),
        )
        .join(
            first,
            and_(first.id == ExcerptPart.passage_id, first.conversation_id == ExcerptPart.conversation_id),
        )
    )


async def quotes(session: AsyncSession, ids: Iterable[int], kind: str, max_chars: int) -> dict[int, Quote]:
    """The words of the excerpts of *ids*, part by part and passage by passage, cut to *max_chars* in all.

    Each passage's piece is read with its part's offsets applied (the first
    passage from the start offset, the last up to the end offset, a span of
    one passage), at most *max_chars* + 1 code points of it, in one
    statement; then the pieces are cut to the budget in reading order, at a
    character boundary. A part's run of passages is capped at *max_chars*
    passages.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = (await session.execute(_quote_rows(wanted, kind, max_chars))).all()
    out: dict[int, Quote] = {}
    budget: dict[int, int] = {}
    current: dict[tuple[int, int], QuotePart] = {}
    for row in rows:
        quote = out.setdefault(row.excerpt_id, Quote(parts=[], truncated=False))
        left = budget.setdefault(row.excerpt_id, max_chars)
        key = (row.excerpt_id, row.part_position)
        part = current.get(key)
        if part is None:
            part = QuotePart(number=row.number, end_number=row.end_number, span_dropped_at=row.span_dropped_at)
            current[key] = part
            quote.parts.append(part)
            quote.span_dropped_at = later(quote.span_dropped_at, row.span_dropped_at)
        if left <= 0:
            quote.truncated = True
            continue
        words, cut = cut_quote(row.piece or "", left)
        quote.truncated = quote.truncated or cut
        budget[row.excerpt_id] = left - len(words)
        part.passages.append(QuotePassage(row.passage_number, row.speaker_id, row.start_ms, words))
    for quote in out.values():
        quote.parts = [p for p in quote.parts if p.passages]
    return out


async def passage_numbers(session: AsyncSession, excerpt_id: int, kind: str) -> set[int]:
    """The numbers of every passage the parts of the excerpt *excerpt_id* cover, uncapped (no text is read)."""
    start, end, rng = aliased(Passage), aliased(Passage), aliased(Passage)
    part = ExcerptPart
    stmt = (
        select(rng.number)
        .select_from(part)
        .join(
            start, and_(start.kind == kind, start.id == part.passage_id, start.conversation_id == part.conversation_id)
        )
        .outerjoin(
            end, and_(end.kind == kind, end.id == part.end_passage_id, end.conversation_id == part.conversation_id)
        )
        .join(
            rng,
            and_(
                rng.kind == kind,
                rng.conversation_id == part.conversation_id,
                rng.position >= start.position,
                rng.position <= func.coalesce(end.position, start.position),
            ),
        )
        .where(part.excerpt_id == excerpt_id)
    )
    return set((await session.scalars(stmt)).all())


def later(a: datetime | None, b: datetime | None) -> datetime | None:
    """The later of two optional times (``None`` when both are)."""
    if a is None or b is None:
        return a or b
    return max(a, b)


def cut_quote(text: str, limit: int) -> tuple[str, bool]:
    """*text* (stripped) cut to *limit* code points at a character boundary, and whether it was cut."""
    text = text.strip()
    if len(text) <= limit:
        return text, False
    try:
        point = safe_split_point(text, limit)
    except BadSplitPointError:  # pragma: no cover - the limit lies inside any longer text
        point = limit
    return text[:point].rstrip(), True


def _quote_rows(ids: list[int], kind: str, max_chars: int) -> Any:
    """One row per passage of each part of the excerpts *ids*, with its piece of text; see :func:`quotes`."""
    start, end, rng = aliased(Passage), aliased(Passage), aliased(Passage)
    part = ExcerptPart
    single = part.end_passage_id.is_(None)
    piece = case(
        (
            and_(single, part.span_start.is_not(None)),
            func.substr(rng.text, part.span_start + 1, part.span_end - part.span_start),
        ),
        (
            and_(~single, rng.id == part.passage_id, part.span_start.is_not(None)),
            func.substr(rng.text, part.span_start + 1),
        ),
        (and_(~single, rng.id == part.end_passage_id, part.span_end.is_not(None)), func.left(rng.text, part.span_end)),
        else_=rng.text,
    )
    return (
        select(
            part.excerpt_id,
            part.position.label("part_position"),
            start.number.label("number"),
            end.number.label("end_number"),
            part.span_dropped_at,
            rng.number.label("passage_number"),
            rng.speaker_id,
            rng.start_ms,
            func.left(piece, max_chars + 1).label("piece"),
        )
        .join(
            start, and_(start.kind == kind, start.id == part.passage_id, start.conversation_id == part.conversation_id)
        )
        .outerjoin(
            end, and_(end.kind == kind, end.id == part.end_passage_id, end.conversation_id == part.conversation_id)
        )
        .join(
            rng,
            and_(
                rng.kind == kind,
                rng.conversation_id == part.conversation_id,
                rng.position >= start.position,
                rng.position <= func.least(func.coalesce(end.position, start.position), start.position + max_chars - 1),
            ),
        )
        .where(id_in(part.excerpt_id, ids))
        .order_by(part.excerpt_id, part.position, rng.position)
    )
