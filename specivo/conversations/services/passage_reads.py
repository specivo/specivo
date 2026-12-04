"""Passages as core reads them: by number, by id, the text of a range, and the parts of a statement over links.

Core keeps passage links (``passage_links``) and meetings; it never names a
``conv`` table itself. It asks here, by conversation or passage ids it
already holds, and gets plain values back (:class:`PassageRef`). Three
functions build part of a core statement instead
(:func:`quote_columns`, :func:`reading_order`, :func:`speakers_naming`):
each is an allowed cross-schema join
(:mod:`specivo.conversations.cross_schema_allowlist`) and tags its SQL.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, literal, select, tuple_
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Subquery

from specivo.conversations.cross_schema_allowlist import comment
from specivo.conversations.models.passage import STATE_LIVE, Passage, Speaker


@dataclass(frozen=True, slots=True)
class PassageRef:
    """One passage as core reads it."""

    id: uuid.UUID
    conversation_id: int
    project_id: int
    kind: str
    number: int
    position: int | None
    start_ms: int | None
    speaker_id: int | None
    text: str


_COLUMNS = (
    Passage.id,
    Passage.conversation_id,
    Passage.project_id,
    Passage.kind,
    Passage.number,
    Passage.position,
    Passage.start_ms,
    Passage.speaker_id,
    Passage.text,
)


def _ref(row: Any) -> PassageRef:
    return PassageRef(*row)


async def passage_by_number(session: AsyncSession, conversation_id: int, kind: str, number: int) -> PassageRef | None:
    """Passage *number* of the conversation, read afresh; None when it has none."""
    row = (
        await session.execute(
            select(*_COLUMNS).where(
                Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.number == number
            )
        )
    ).first()
    return _ref(row) if row is not None else None


async def passage_times_by_number(
    session: AsyncSession, kind: str, wanted: Iterable[tuple[int, int]]
) -> dict[tuple[int, int], datetime]:
    """When each passage of *wanted* (``(conversation id, passage number)``) last changed, if it exists.

    One query for any number of passages; no text is read. A number with no
    passage (never given, or deleted) is left out.
    """
    pairs = sorted(set(wanted))
    if not pairs:
        return {}
    rows = await session.execute(
        select(Passage.conversation_id, Passage.number, Passage.updated_at).where(
            Passage.kind == kind,
            Passage.state == STATE_LIVE,
            tuple_(Passage.conversation_id, Passage.number).in_(pairs),
        )
    )
    return {(int(cid), int(number)): updated for cid, number, updated in rows.all()}


async def passages_by_ids(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, PassageRef]:
    """The passages of *ids* that exist, by id (any conversation, any kind)."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(*_COLUMNS).where(Passage.id.in_(wanted)))
    return {ref.id: ref for ref in map(_ref, rows.all())}


async def passage_homes(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The conversation of each of *ids* that exists, by passage id; no text is read (sweeps, checks)."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(Passage.id, Passage.conversation_id).where(Passage.id.in_(wanted)))
    return {pid: int(cid) for pid, cid in rows.all()}


async def texts_between(
    session: AsyncSession, conversation_id: int, kind: str, first_position: int | None, last_position: int | None
) -> list[str]:
    """The texts of the conversation's passages from *first_position* to *last_position*, in reading order."""
    rows = await session.execute(
        select(Passage.text)
        .where(
            Passage.kind == kind,
            Passage.conversation_id == conversation_id,
            Passage.position.between(first_position, last_position),
        )
        .order_by(Passage.position)
    )
    return list(rows.scalars())


async def scan_texts(
    session: AsyncSession,
    conversation_id: int,
    kind: str,
    *,
    after: uuid.UUID,
    limit: int,
    ids: Sequence[uuid.UUID] | None = None,
) -> list[tuple[uuid.UUID, int, str]]:
    """``(id, number, text)`` of up to *limit* passages with an id after *after*, by id (of *ids* only, when given)."""
    stmt = select(Passage.id, Passage.number, Passage.text).where(
        Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.id > after
    )
    if ids is not None:
        stmt = stmt.where(Passage.id.in_(sorted(set(ids))))
    return [(pid, number, text) for pid, number, text in await session.execute(stmt.order_by(Passage.id).limit(limit))]


async def last_passage_ms(session: AsyncSession, kind: str, conversation_ids: Iterable[int]) -> dict[int, int]:
    """The latest passage time (end, else start) of each conversation, by conversation id; one query."""
    ids = sorted(set(conversation_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Passage.conversation_id, func.max(func.coalesce(Passage.end_ms, Passage.start_ms)))
        .where(Passage.kind == kind, Passage.conversation_id.in_(ids))
        .group_by(Passage.conversation_id)
    )
    return {cid: int(end) for cid, end in rows.all() if end is not None}


async def mapped_external_ids(session: AsyncSession, conversation_id: int) -> set[int]:
    """The external participants the conversation's speakers are mapped to."""
    rows = await session.scalars(
        select(Speaker.external_participant_id).where(
            Speaker.conversation_id == conversation_id, Speaker.external_participant_id.is_not(None)
        )
    )
    return {eid for eid in rows if eid is not None}


def speakers_naming(external_participant_id: Any, conversation_ids: Select[Any]) -> ColumnElement[bool]:
    """True where a speaker of one of *conversation_ids* (a core select of ids) is mapped to that person.

    The allowed join ``external_participant_use``.
    """
    return exists(
        select(Speaker.id)
        .prefix_with(comment("external_participant_use"))
        .where(
            Speaker.external_participant_id == external_participant_id,
            Speaker.conversation_id.in_(conversation_ids),
        )
    )


def quote_columns(links: Subquery, kind: str, max_chars: int) -> Select[Any]:
    """*links* with their passages' quote parts.

    *links* has the columns ``conversation_id``, ``passage_id``,
    ``end_passage_id``, ``span_start`` and ``span_end`` (of a range: where
    its words begin in the first passage and stop in the last, in code
    points; NULL for the whole passage at that end). Adds the start
    passage's ``number``, ``text``, ``start_ms``, ``speaker_id`` and
    ``position``, and ``range_text``: the passages of a range in reading
    order, the first from its start offset and the last up to its end offset,
    each cut to *max_chars* + 1 code points, joined with a space and cut again
    (enough for any quote; at most *max_chars* passages). A link whose start
    passage is gone is left out. The allowed join ``passage_link_quotes``; the
    caller orders, pages and counts.
    """
    start, end, rng = aliased(Passage), aliased(Passage), aliased(Passage)
    # PostgreSQL's substr and left count characters, which are code points in UTF-8, as the offsets are.
    piece = case(
        (
            and_(rng.id == links.c.passage_id, links.c.span_start.is_not(None)),
            func.substr(rng.text, links.c.span_start + 1),
        ),
        (and_(rng.id == links.c.end_passage_id, links.c.span_end.is_not(None)), func.left(rng.text, links.c.span_end)),
        else_=rng.text,
    )
    # Positions run 1..n without gaps, so the first passages of a range are a range of positions.
    range_text = (
        select(
            func.left(
                func.string_agg(func.left(piece, max_chars + 1), aggregate_order_by(literal(" "), rng.position)),
                max_chars + 1,
            )
        )
        .where(
            rng.kind == kind,
            rng.conversation_id == links.c.conversation_id,
            rng.position >= start.position,
            rng.position <= func.least(end.position, start.position + max_chars - 1),
        )
        .correlate(links, start, end)
        .scalar_subquery()
    )
    return (
        select(
            links,
            start.number.label("passage_number_now"),
            start.text.label("passage_text"),
            start.start_ms.label("passage_start_ms"),
            start.speaker_id.label("passage_speaker_id"),
            start.position.label("passage_position"),
            range_text.label("range_text"),
        )
        .prefix_with(comment("passage_link_quotes"))
        .join(
            start,
            (start.kind == kind)
            & (start.id == links.c.passage_id)
            & (start.conversation_id == links.c.conversation_id),
        )
        .outerjoin(
            end,
            (end.kind == kind) & (end.id == links.c.end_passage_id) & (end.conversation_id == links.c.conversation_id),
        )
    )


def reading_order(links: Subquery, kind: str) -> Select[Any]:
    """*links* (columns ``conversation_id``, ``passage_id``) with their start passage's ``passage_position``.

    A link whose start passage is gone is left out. The allowed join
    ``passage_link_order``; the caller orders, pages and counts.
    """
    start = aliased(Passage)
    return (
        select(links, start.position.label("passage_position"))
        .prefix_with(comment("passage_link_order"))
        .join(
            start,
            (start.kind == kind)
            & (start.id == links.c.passage_id)
            & (start.conversation_id == links.c.conversation_id),
        )
    )
