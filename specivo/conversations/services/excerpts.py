"""Excerpts: make, change, read and remove the citable selections of a conversation.

An excerpt is one or more **parts**, each a continuous run of passages with
optional offsets at its ends (``models.excerpt``). Core asks for one from a
list of ranges by passage number (:class:`PartIn`); this module resolves the
numbers in the conversation, checks the offsets, and stores the parts
**normalised** (:func:`normalize`):

- each part's offsets lie inside its passages' texts (422 ``bad_link_span``,
  widened to whole characters as a redaction is) and a range runs forward
  (422 ``bad_passage_range``); an unknown number is 404;
- the parts are sorted by time (reading position, then offset), and parts
  that overlap or touch (the next one begins where the previous one stops,
  or at the start of the passage right after the one it ends with) are
  merged into one, so the same selection gives the same excerpt whatever
  the order of the input;
- at most :data:`MAX_PARTS` parts remain (422 ``excerpt_too_many_parts``).

All parts lie in the excerpt's conversation by construction: numbers are
resolved in that conversation only.

The caller (core) checks who may write, holds the owner's and the
conversation's row locks, and stamps provenance (the columns of
``STAMP_COLUMNS``). Readers get plain values (``excerpt_reads``), never
rows. Who may read an excerpt is the conversation's owner's rule, applied by
the caller.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.conversations.models.excerpt import MAX_PARTS, STAMP_COLUMNS, Excerpt, ExcerptPart
from specivo.conversations.models.passage import Passage
from specivo.conversations.services.excerpt_reads import ExcerptRef, by_ids, later
from specivo.conversations.services.transcript_text import (
    BadSpanError,
    redaction_span,
)
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in

CODE_BAD_RANGE = "bad_passage_range"
CODE_BAD_SPAN = "bad_link_span"
CODE_TOO_MANY_PARTS = "excerpt_too_many_parts"

#: A part as code points: ``(position, offset)`` of its first word and of where its words stop (exclusive).
Point = tuple[int, int]


@dataclass(frozen=True, slots=True)
class PartIn:
    """One part as a caller asks for it: passages *first* to *last* (None: *first* only), offsets optional.

    ``start_offset``: where the words begin in the first passage (code points;
    None: at its start). ``end_offset``: where they stop in the last (None: at
    its end).
    """

    first: int
    last: int | None = None
    start_offset: int | None = None
    end_offset: int | None = None


@dataclass(frozen=True, slots=True)
class _Passage:
    """What normalising needs of a passage."""

    id: uuid.UUID
    number: int
    position: int
    length: int


@dataclass(frozen=True, slots=True)
class _Span:
    """A part in reading coordinates; ``dropped``: when an offset of it was given up (kept through a merge)."""

    start: Point
    end: Point
    dropped: datetime | None = None


def _bad_span(field_name: str) -> AppError:
    return AppError(
        code=CODE_BAD_SPAN,
        message=_("The span must lie inside the passage's text."),
        status_code=422,
        field=field_name,
    )


def _bad_range() -> AppError:
    return AppError(
        code=CODE_BAD_RANGE,
        message=_("A range ends on a later passage of the same meeting."),
        status_code=422,
        field="parts",
    )


def _too_many() -> AppError:
    return AppError(
        code=CODE_TOO_MANY_PARTS,
        message=_("An excerpt holds at most %(count)d parts.") % {"count": MAX_PARTS},
        status_code=422,
        field="parts",
    )


def passage_not_found() -> NotFoundError:
    return NotFoundError(_("The meeting has no passage with this number"))


# ---------------------------------------------------------------------------
# Normalising
# ---------------------------------------------------------------------------


def _touches(previous: _Span, following: _Span, by_position: Mapping[int, _Passage]) -> bool:
    """Whether *following* overlaps *previous* or begins right where it stops (same passage, or the next one)."""
    if following.start <= previous.end:
        return True
    end_position, end_offset = previous.end
    stops_at_end = end_offset >= by_position[end_position].length
    return stops_at_end and following.start == (end_position + 1, 0)


def merge_spans(spans: Iterable[_Span], by_position: Mapping[int, _Passage]) -> list[_Span]:
    """*spans* sorted by time, with those that overlap or touch merged into one."""
    out: list[_Span] = []
    for span in sorted(spans, key=lambda s: (s.start, s.end)):
        if out and _touches(out[-1], span, by_position):
            last = out[-1]
            out[-1] = _Span(last.start, max(last.end, span.end), later(last.dropped, span.dropped))
        else:
            out.append(span)
    return out


def _columns(span: _Span, by_position: Mapping[int, _Passage]) -> dict[str, Any]:
    """The part columns of *span*: no offset at a passage's own start or end of a range, none for a whole passage."""
    first, last = by_position[span.start[0]], by_position[span.end[0]]
    start, end = span.start[1], span.end[1]
    columns: dict[str, Any] = {
        "passage_id": first.id,
        "passage_number": first.number,
        "span_dropped_at": span.dropped,
    }
    if first.id == last.id:
        whole = start == 0 and end >= first.length
        return {
            **columns,
            "end_passage_id": None,
            "end_passage_number": None,
            "span_start": None if whole else start,
            "span_end": None if whole else end,
        }
    return {
        **columns,
        "end_passage_id": last.id,
        "end_passage_number": last.number,
        "span_start": start or None,
        "span_end": None if end >= last.length else end,
    }


def _widened(text: str, start: int, end: int, field_name: str) -> tuple[int, int]:
    """*start*..*end* of *text* on whole characters; 422 ``bad_link_span`` unless ``0 <= start < end <= len``."""
    try:
        return redaction_span(text, start, end)
    except BadSpanError as exc:
        raise _bad_span(field_name) from exc


def _requested_span(part: PartIn, first: Passage, last: Passage) -> _Span:
    """*part* in reading coordinates, offsets checked against the texts and widened to whole characters."""
    first_position, last_position = _position_of(first), _position_of(last)
    if last_position < first_position:
        raise _bad_range()
    if first.id == last.id and part.start_offset is not None and part.end_offset is not None:
        start, end = _widened(first.text, part.start_offset, part.end_offset, "end_offset")
    else:
        start = 0
        if part.start_offset is not None:
            start = _widened(first.text, part.start_offset, len(first.text), "start_offset")[0]
        end = len(last.text)
        if part.end_offset is not None:
            end = _widened(last.text, 0, part.end_offset, "end_offset")[1]
        if first.id == last.id and start >= end and first.text:  # pragma: no cover - widening keeps start < end
            raise _bad_span("end_offset")
    return _Span((first_position, start), (last_position, end))


async def _passages_by_number(
    session: AsyncSession, conversation_id: int, kind: str, numbers: set[int]
) -> dict[int, Passage]:
    rows = await session.execute(
        select(Passage).where(
            Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.number.in_(sorted(numbers))
        )
    )
    return {p.number: p for p in rows.scalars()}


async def _resolved(
    session: AsyncSession, conversation_id: int, kind: str, parts: Sequence[PartIn]
) -> tuple[list[_Span], dict[int, _Passage]]:
    """The requested parts as spans, and the passages at their ends by position; 404 for an unknown number."""
    if not parts:
        raise AppError(code="validation_error", message=_("Give at least one part."), status_code=422, field="parts")
    if len(parts) > MAX_PARTS:
        raise _too_many()
    numbers = {n for part in parts for n in (part.first, part.last) if n is not None}
    found = await _passages_by_number(session, conversation_id, kind, numbers)
    if len(found) < len(numbers):
        raise passage_not_found()
    spans = [_requested_span(p, found[p.first], found[p.last if p.last is not None else p.first]) for p in parts]
    by_position = {_position_of(p): _Passage(p.id, p.number, _position_of(p), len(p.text)) for p in found.values()}
    return spans, by_position


def _position_of(passage: Passage) -> int:
    """A meeting passage's position (never NULL for a meeting, ``ck_passages_meeting_position``)."""
    if passage.position is None:
        raise _bad_range()
    return int(passage.position)


async def _fill_between(
    session: AsyncSession, conversation_id: int, kind: str | None, by_position: dict[int, _Passage]
) -> None:
    """Add the passages right after each known one, so :func:`_touches` can tell a gap from adjacency."""
    wanted = sorted({position + 1 for position in by_position} - set(by_position))
    if not wanted:
        return
    stmt = select(Passage.id, Passage.number, Passage.position, func.length(Passage.text)).where(
        Passage.conversation_id == conversation_id, Passage.position.in_(wanted)
    )
    if kind is not None:
        stmt = stmt.where(Passage.kind == kind)
    rows = await session.execute(stmt)
    for pid, number, position, length in rows.all():
        by_position[int(position)] = _Passage(pid, int(number), int(position), int(length))


def _part_rows(excerpt: Excerpt, spans: list[_Span], by_position: Mapping[int, _Passage]) -> list[dict[str, Any]]:
    return [
        {
            "excerpt_id": excerpt.id,
            "conversation_id": excerpt.conversation_id,
            "position": index,
            **_columns(span, by_position),
        }
        for index, span in enumerate(spans, start=1)
    ]


async def _write_parts(
    session: AsyncSession, excerpt: Excerpt, spans: list[_Span], by_position: Mapping[int, _Passage]
) -> None:
    await session.execute(
        delete(ExcerptPart).where(ExcerptPart.excerpt_id == excerpt.id).execution_options(synchronize_session=False)
    )
    await session.execute(insert(ExcerptPart), _part_rows(excerpt, spans, by_position))


async def _normalized(
    session: AsyncSession, conversation_id: int, kind: str, parts: Sequence[PartIn]
) -> tuple[list[_Span], dict[int, _Passage]]:
    spans, by_position = await _resolved(session, conversation_id, kind, parts)
    await _fill_between(session, conversation_id, kind, by_position)
    merged = merge_spans(spans, by_position)
    if len(merged) > MAX_PARTS:  # pragma: no cover - merging never adds parts
        raise _too_many()
    return merged, by_position


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _stamp_values(stamp: Mapping[str, Any]) -> dict[str, Any]:
    return {name: stamp[name] for name in STAMP_COLUMNS if name in stamp}


async def create(
    session: AsyncSession,
    conversation_id: int,
    kind: str,
    parts: Sequence[PartIn],
    stamp: Mapping[str, Any],
    *,
    title: str | None = None,
) -> ExcerptRef:
    """A new excerpt of *parts* (normalised; see the module docstring), stamped with *stamp*."""
    spans, by_position = await _normalized(session, conversation_id, kind, parts)
    excerpt = Excerpt(conversation_id=conversation_id, title=title, **_stamp_values(stamp))
    session.add(excerpt)
    await session.flush()
    await session.execute(insert(ExcerptPart), _part_rows(excerpt, spans, by_position))
    return (await by_ids(session, [excerpt.id]))[excerpt.id]


async def create_whole_passages(
    session: AsyncSession, conversation_id: int, passages: Sequence[tuple[uuid.UUID, int]], stamp: Mapping[str, Any]
) -> list[int]:
    """One excerpt per ``(passage id, number)`` of *passages*, each the whole passage; their ids, in order."""
    if not passages:
        return []
    values = _stamp_values(stamp)
    ids = list(
        (
            await session.execute(
                insert(Excerpt).returning(Excerpt.id, sort_by_parameter_order=True),
                [{"conversation_id": conversation_id, **values} for _p in passages],
            )
        ).scalars()
    )
    await session.execute(
        insert(ExcerptPart),
        [
            {
                "excerpt_id": excerpt_id,
                "conversation_id": conversation_id,
                "position": 1,
                "passage_id": passage_id,
                "passage_number": number,
            }
            for excerpt_id, (passage_id, number) in zip(ids, passages, strict=True)
        ],
    )
    return ids


async def _excerpt_row(session: AsyncSession, excerpt_id: int, conversation_id: int) -> Excerpt:
    excerpt = await session.scalar(
        select(Excerpt)
        .where(Excerpt.id == excerpt_id, Excerpt.conversation_id == conversation_id)
        .execution_options(populate_existing=True)
    )
    if excerpt is None:
        raise NotFoundError(_("Excerpt not found"))
    return excerpt


async def update(
    session: AsyncSession,
    conversation_id: int,
    kind: str,
    excerpt_id: int,
    *,
    parts: Sequence[PartIn] | None = None,
    title: str | None = None,
    set_title: bool = False,
) -> ExcerptRef:
    """Replace the parts of excerpt *excerpt_id* (when *parts* is given) and its title (with *set_title*)."""
    excerpt = await _excerpt_row(session, excerpt_id, conversation_id)
    if set_title:
        excerpt.title = title
    if parts is not None:
        spans, by_position = await _normalized(session, conversation_id, kind, parts)
        await _write_parts(session, excerpt, spans, by_position)
        excerpt.updated_at = func.now()
    await session.flush()
    return (await by_ids(session, [excerpt.id]))[excerpt.id]


async def move_to_passage(session: AsyncSession, excerpt_id: int, passage_id: uuid.UUID, number: int) -> None:
    """Make excerpt *excerpt_id* the whole of one passage (the issue-key rule's excerpt follows its key)."""
    excerpt = await session.get(Excerpt, excerpt_id)
    if excerpt is None:
        return
    await session.execute(
        delete(ExcerptPart).where(ExcerptPart.excerpt_id == excerpt_id).execution_options(synchronize_session=False)
    )
    await session.execute(
        insert(ExcerptPart),
        [
            {
                "excerpt_id": excerpt_id,
                "conversation_id": excerpt.conversation_id,
                "position": 1,
                "passage_id": passage_id,
                "passage_number": number,
            }
        ],
    )


async def delete_excerpts(session: AsyncSession, ids: Iterable[int]) -> None:
    """Delete the excerpts of *ids* and their parts (the caller has dealt with what pointed at them)."""
    wanted = sorted(set(ids))
    if wanted:
        await session.execute(
            delete(Excerpt).where(id_in(Excerpt.id, wanted)).execution_options(synchronize_session=False)
        )


# ---------------------------------------------------------------------------
# Normalising again after a transcript change
# ---------------------------------------------------------------------------

_CURRENT = ("passage_id", "passage_number", "end_passage_id", "end_passage_number", "span_start", "span_end")


async def renormalize(session: AsyncSession, conversation_id: int, ids: Iterable[int]) -> None:
    """Sort and merge again the parts of the excerpts *ids* (after a transcript change moved them).

    An excerpt with a part whose passage is gone (drift) is left as it is,
    and so is one of a chat, whose messages have no position (``chat_excerpts``).
    A part a change left empty (its start at or after its end) is dropped,
    unless it is the excerpt's only one.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return
    start, end = aliased(Passage), aliased(Passage)
    rows = (
        await session.execute(
            select(
                ExcerptPart,
                start.position,
                func.length(start.text),
                end.position,
                func.length(end.text),
                end.id,
            )
            .join(start, and_(start.id == ExcerptPart.passage_id, start.conversation_id == conversation_id))
            .outerjoin(end, and_(end.id == ExcerptPart.end_passage_id, end.conversation_id == conversation_id))
            .where(id_in(ExcerptPart.excerpt_id, wanted), ExcerptPart.conversation_id == conversation_id)
            .order_by(ExcerptPart.excerpt_id, ExcerptPart.position)
            # The hooks move parts with bulk statements: read the rows as stored, not as loaded before.
            .execution_options(populate_existing=True)
        )
    ).all()
    grouped: dict[int, list[Any]] = {}
    for row in rows:
        grouped.setdefault(row[0].excerpt_id, []).append(row)
    counts = dict(
        (
            await session.execute(
                select(ExcerptPart.excerpt_id, func.count())
                .where(id_in(ExcerptPart.excerpt_id, list(grouped)))
                .group_by(ExcerptPart.excerpt_id)
            )
        ).all()
    )
    for excerpt_id, parts in grouped.items():
        if any(p[1] is None for p in parts):
            continue
        if len(parts) != counts.get(excerpt_id) or any(p[0].end_passage_id is not None and p[5] is None for p in parts):
            continue  # a passage of a part is gone: leave the excerpt for the orphan sweep to report
        await _renormalize_one(session, conversation_id, excerpt_id, parts)


def _stored_spans(parts: list[Any]) -> tuple[list[_Span], dict[int, _Passage]]:
    """The stored parts (rows of :func:`renormalize`) as spans, and the passages at their ends by position."""
    by_position: dict[int, _Passage] = {}
    spans: list[_Span] = []
    for part, s_pos, s_len, e_pos, e_len, _e_id in parts:
        s_pos, s_len = int(s_pos), int(s_len)
        by_position[s_pos] = _Passage(part.passage_id, part.passage_number, s_pos, s_len)
        if part.end_passage_id is None:
            whole = part.span_start is None
            spans.append(
                _Span(
                    (s_pos, 0 if whole else part.span_start),
                    (s_pos, s_len if whole else part.span_end),
                    part.span_dropped_at,
                )
            )
            continue
        e_pos, e_len = int(e_pos), int(e_len)
        by_position[e_pos] = _Passage(part.end_passage_id, int(part.end_passage_number), e_pos, e_len)
        end_offset = e_len if part.span_end is None else part.span_end
        spans.append(_Span((s_pos, part.span_start or 0), (e_pos, end_offset), part.span_dropped_at))
    return spans, by_position


def _unchanged(parts: list[Any], new: list[dict[str, Any]]) -> bool:
    """Whether the normalised columns *new* are what the stored *parts* already hold."""
    current = [{name: getattr(p[0], name) for name in _CURRENT} for p in parts]
    return [{name: row[name] for name in _CURRENT} for row in new] == current


async def _renormalize_one(session: AsyncSession, conversation_id: int, excerpt_id: int, parts: list[Any]) -> None:
    spans, by_position = _stored_spans(parts)
    kept = [s for s in spans if s.start < s.end] or spans[:1]
    await _fill_between(session, conversation_id, None, by_position)
    merged = merge_spans(kept, by_position)
    if _unchanged(parts, [_columns(span, by_position) for span in merged]):
        return
    excerpt = await session.get(Excerpt, excerpt_id)
    if excerpt is not None:
        await _write_parts(session, excerpt, merged, by_position)
