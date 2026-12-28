"""How excerpt parts follow transcript edits: split, merge, edit, redact, delete and replace.

Transcript review and import call these first among the passage hooks
(:mod:`~specivo.conversations.services.passage_hooks`), inside the edit's
transaction, under the owner's and the conversation's row locks. Offsets
count code points. A part names its passages by id and number, without a
foreign key, so every move sets the numbers with the ids. The rules are
those passage links followed before excerpts, applied to each part:

- **split**: a span with words only in the second part of the passage moves
  there, rebased; a span with words in both becomes a range of both, and a
  part of the whole passage a range of both parts (no words are lost); each
  end of a range on the passage goes to the part that holds its offset (an
  end without one goes to the second part, a start without one stays on the
  first); the rest stay on the first part, their spans clamped to its text.
  An excerpt of the issue-key rule stays on the first part, whole (core
  moves it to the part that still says its key).
- **merge**: every part keeps quoting exactly the words it quoted
  (``excerpt_extents.merged_extent``); an issue-key rule excerpt stays the
  whole merged passage.
- **redact**: a span wholly before the hidden range stays, one wholly after
  moves by the change in length, one that overlaps it is widened or cut to
  cover the placeholder; a range's offset inside the hidden range moves to
  the placeholder's edge.
- **edit**: a span whose exact words are still in the new text moves with
  them (``remap_spans``); one whose words changed is given up (the whole
  passage at that end), ``span_dropped_at`` saying when.
- **delete**: a part of only that passage goes; a range that starts or ends
  on it now starts at the next passage or ends at the previous one (a range
  left with one passage becomes a part of that passage). An excerpt left
  without parts is removed, and core is told first (:func:`register_excerpts_removed`)
  so it removes or clears what pointed at it.
- **retention** (:func:`expire`): the same for every passage of a stretch of
  time at once, with nobody as the actor.
- **replace import**: every excerpt of the conversation is removed the same way.

After each change the excerpts it touched are normalised again
(:func:`settle`, from the re-index hook every change calls): parts that now
overlap or touch are merged, so an excerpt stays sorted and without overlaps.

Whether a passage may be deleted at all is core's decision (a held link on
an excerpt with a part starting or ending on it blocks it), asked before
these run.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import Update, and_, case, delete, func, literal, not_, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations.models.excerpt import DETAIL_ISSUE_KEY, ORIGIN_RULE, Excerpt, ExcerptPart
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER, Passage
from specivo.conversations.services import excerpt_reads, excerpts
from specivo.conversations.services.excerpt_extents import Extent, Merge, MergeLayout, merged_extent
from specivo.conversations.services.transcript_text import remap_spans
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: What removed the excerpts, as core's audit names it.
TRIGGER_DELETE = "delete"
TRIGGER_REPLACE = "replace"
TRIGGER_RETENTION = "retention"

#: Core removes or clears what pointed at excerpts about to go: ``(session, excerpt ids, actor, trigger)``;
#: no actor when retention removes them.
ExcerptsRemoved = Callable[[AsyncSession, Sequence[int], "User | None", str], Awaitable[None]]
_removed_hooks: list[ExcerptsRemoved] = []

_TOUCHED = "specivo:excerpts_touched"
_UNSYNCED: dict[str, Any] = {"synchronize_session": False}
P = ExcerptPart


def register_excerpts_removed(hook: ExcerptsRemoved) -> None:
    """Call *hook* before excerpts go with their passages (core's passage links, decisions, action items)."""
    if hook not in _removed_hooks:
        _removed_hooks.append(hook)


def unregister_excerpts_removed(hook: ExcerptsRemoved) -> None:
    """Remove a hook registered with :func:`register_excerpts_removed` (tests)."""
    if hook in _removed_hooks:
        _removed_hooks.remove(hook)


async def remove(session: AsyncSession, ids: Sequence[int], actor: User | None, trigger: str) -> None:
    """Tell core, then delete the excerpts of *ids*."""
    from specivo.conversations import ports

    wanted = sorted(set(ids))
    if not wanted:
        return
    ports.ensure_core()
    for hook in _removed_hooks:
        await hook(session, wanted, actor, trigger)
    await excerpts.delete_excerpts(session, wanted)


def _touch(session: AsyncSession, ids: Sequence[int] | set[int]) -> None:
    session.info.setdefault(_TOUCHED, set()).update(ids)


async def _touch_on(session: AsyncSession, *passage_ids: uuid.UUID) -> None:
    _touch(session, await excerpt_reads.ids_ending_on(session, passage_ids))


def _follows() -> ColumnElement[bool]:
    """Parts of the issue-key rule's excerpts: they stay one whole passage through a split or a merge."""
    return P.excerpt_id.in_(
        select(Excerpt.id).where(Excerpt.origin == ORIGIN_RULE, Excerpt.origin_detail == DETAIL_ISSUE_KEY)
    )


async def _passage(session: AsyncSession, passage_id: uuid.UUID) -> Passage:
    found = await session.scalar(select(Passage).where(Passage.id == passage_id))
    if found is None:  # pragma: no cover - the hooks run on passages that are there
        raise LookupError(f"passage {passage_id} is gone")
    return found


def _moves() -> Update:
    return update(P).execution_options(**_UNSYNCED)


def _clamp_spans(passage_id: uuid.UUID, length: int) -> Update:
    """Spans of one passage cut to *length*; one left empty covers the passage, and says when."""
    start, end = func.least(P.span_start, length), func.least(P.span_end, length)
    return (
        _moves()
        .where(P.passage_id == passage_id, P.end_passage_id.is_(None), P.span_start.is_not(None))
        .values(
            span_start=func.nullif(start, end),
            span_end=func.nullif(end, start),
            span_dropped_at=case((start >= end, func.now()), else_=P.span_dropped_at),
        )
    )


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


async def on_split(session: AsyncSession, passage_id: uuid.UUID, new_passage_id: uuid.UUID, second_offset: int) -> None:
    """Passage *passage_id* was split; its second part, beginning at *second_offset* of the old text, is new."""
    first, second = await _passage(session, passage_id), await _passage(session, new_passage_id)
    first_length, second_length = len(first.text), len(second.text)
    await _split_ranges(session, passage_id, second, first_length, second_offset)
    mine = and_(P.passage_id == passage_id, P.end_passage_id.is_(None), not_(_follows()))
    # A part of the whole passage now covers both parts: a range.
    await session.execute(
        _moves().where(mine, P.span_end.is_(None)).values(end_passage_id=second.id, end_passage_number=second.number)
    )
    # A span with words in the second part only goes with it (the whitespace at the cut is gone).
    await session.execute(
        _moves()
        .where(mine, P.span_start >= first_length, P.span_end > second_offset)
        .values(
            passage_id=second.id,
            passage_number=second.number,
            span_start=func.greatest(P.span_start - second_offset, 0),
            span_end=P.span_end - second_offset,
        )
    )
    # A span with words in both parts: a range of both, from its start in the first to its end in the second.
    await session.execute(
        _moves()
        .where(mine, P.span_start < first_length, P.span_end > second_offset)
        .values(
            end_passage_id=second.id,
            end_passage_number=second.number,
            span_start=func.nullif(P.span_start, 0),
            span_end=func.nullif(P.span_end - second_offset, second_length),
        )
    )
    await session.execute(_clamp_spans(passage_id, first_length))
    await _touch_on(session, passage_id, new_passage_id)


async def _split_ranges(
    session: AsyncSession, passage_id: uuid.UUID, second: Passage, first_length: int, second_offset: int
) -> None:
    """Ranges starting or ending on the split passage: each end goes to the part that holds its offset."""
    second_length = len(second.text)
    ending = P.end_passage_id == passage_id
    await session.execute(
        _moves()
        .where(ending, or_(P.span_end.is_(None), P.span_end > second_offset))
        .values(
            end_passage_id=second.id,
            end_passage_number=second.number,
            span_end=func.nullif(P.span_end - second_offset, second_length),
        )
    )
    await session.execute(_moves().where(ending, P.span_end >= first_length).values(span_end=None))
    starting = and_(P.passage_id == passage_id, P.end_passage_id.is_not(None))
    await session.execute(
        _moves()
        .where(starting, P.span_start >= first_length)
        .values(
            passage_id=second.id,
            passage_number=second.number,
            span_start=func.nullif(func.greatest(P.span_start - second_offset, 0), 0),
        )
    )


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


async def on_merge(session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, shift: int) -> None:
    """Passage *second_id* goes into *first_id* (both texts still the old ones); every part keeps its words."""
    first, second = await _passage(session, first_id), await _passage(session, second_id)
    merge = Merge(first_id, second_id, MergeLayout.of(first.text, second.text, shift))
    both = (first_id, second_id)
    rows = list(
        (
            await session.execute(
                select(P)
                .where(or_(P.passage_id.in_(both), P.end_passage_id.in_(both)))
                .order_by(P.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not rows:
        return
    follows = set(
        (
            await session.execute(
                select(Excerpt.id).where(
                    Excerpt.id.in_({r.excerpt_id for r in rows}),
                    Excerpt.origin == ORIGIN_RULE,
                    Excerpt.origin_detail == DETAIL_ISSUE_KEY,
                )
            )
        ).scalars()
    )
    for row in rows:
        _write(row, merged_extent(_extent(row), merge, follows_text=row.excerpt_id in follows), first.number)
    await session.flush()
    _touch(session, {row.excerpt_id for row in rows})


def _extent(part: ExcerptPart) -> Extent:
    return Extent(part.passage_id, part.span_start, part.end_passage_id, part.span_end)


def _write(part: ExcerptPart, extent: Extent, first_number: int) -> None:
    """Store *extent* on *part*; a passage it moves to is the merged one (number *first_number*)."""
    if extent.passage_id != part.passage_id:
        part.passage_id, part.passage_number = extent.passage_id, first_number
    if extent.end_passage_id is None:
        part.end_passage_id = part.end_passage_number = None
    elif extent.end_passage_id != part.end_passage_id:
        part.end_passage_id, part.end_passage_number = extent.end_passage_id, first_number
    part.span_start, part.span_end = extent.start, extent.end
    if extent.dropped:
        part.span_dropped_at = func.now()


# ---------------------------------------------------------------------------
# Redact, edit
# ---------------------------------------------------------------------------


async def on_redact(session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:
    """Code points *start*..*end* of the old text are now a placeholder of *length* code points."""
    delta = length - (end - start)
    on_passage = and_(P.passage_id == passage_id, P.end_passage_id.is_(None), P.span_start.is_not(None))
    # Overlapping it: widened or cut to cover the placeholder. First, so a span moved below is not taken for one.
    await session.execute(
        _moves()
        .where(on_passage, P.span_start < end, P.span_end > start)
        .values(span_start=func.least(P.span_start, start), span_end=func.greatest(P.span_end + delta, start + length))
    )
    # Wholly after the hidden range: moved by the change in length.
    await session.execute(
        _moves()
        .where(on_passage, P.span_start >= end)
        .values(span_start=P.span_start + delta, span_end=P.span_end + delta)
    )
    # The ends of ranges on the passage: an offset in the hidden range moves to the placeholder's edge.
    offset = P.span_start
    await session.execute(
        _moves()
        .where(P.passage_id == passage_id, P.end_passage_id.is_not(None), offset > start)
        .values(span_start=func.nullif(case((offset >= end, offset + delta), else_=start), 0))
    )
    offset, new_length = P.span_end, len((await _passage(session, passage_id)).text)
    await session.execute(
        _moves()
        .where(P.end_passage_id == passage_id, offset > start)
        .values(span_end=func.nullif(case((offset >= end, offset + delta), else_=start + length), new_length))
    )
    await _touch_on(session, passage_id)


async def on_edit(session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:
    """The passage's text changed (already stored): carry or give up the offsets of its parts."""
    parts = list(
        (
            await session.execute(
                select(P)
                .where(
                    or_(
                        and_(P.passage_id == passage_id, P.span_start.is_not(None)),
                        and_(P.end_passage_id == passage_id, P.span_end.is_not(None)),
                    )
                )
                .order_by(P.id)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )
    if not parts:
        return
    quoted = [_words_on(part, passage_id, old_text) for part in parts]
    spans = remap_spans(old_text, new_text, quoted, (REDACTED_PLACEHOLDER,))
    for part, span in zip(parts, spans, strict=True):
        _follow_edit(part, passage_id, span, len(new_text))
    await session.flush()
    _touch(session, {part.excerpt_id for part in parts})


def _words_on(part: ExcerptPart, passage_id: uuid.UUID, text: str) -> tuple[int, int]:
    """The words of the old *text* that hold *part* in place: its span, or the word at a range's offset."""
    if part.end_passage_id is None:
        return (part.span_start or 0, part.span_end or 0)
    if part.passage_id == passage_id:
        start = part.span_start or 0
        return (start, _word_end(text, start))
    end = part.span_end or 0
    return (_word_start(text, end), end)


def _word_end(text: str, at: int) -> int:
    """Where the first word from *at* ends (whitespace before it skipped)."""
    while at < len(text) and text[at].isspace():
        at += 1
    while at < len(text) and not text[at].isspace():
        at += 1
    return at


def _word_start(text: str, at: int) -> int:
    """Where the last word before *at* begins (whitespace after it skipped)."""
    while at > 0 and text[at - 1].isspace():
        at -= 1
    while at > 0 and not text[at - 1].isspace():
        at -= 1
    return at


def _follow_edit(part: ExcerptPart, passage_id: uuid.UUID, span: tuple[int, int] | None, length: int) -> None:
    """Set *part*'s offsets in the edited passage (now *length* long) to *span*; None gives them up."""
    if part.end_passage_id is None:
        part.span_start, part.span_end = span if span is not None else (None, None)
    elif part.passage_id == passage_id:
        part.span_start = (span[0] or None) if span is not None else None
    else:
        part.span_end = span[1] if span is not None and span[1] < length else None
    if span is None:
        part.span_dropped_at = func.now()


# ---------------------------------------------------------------------------
# Delete, replace
# ---------------------------------------------------------------------------


async def _neighbour(session: AsyncSession, passage: Passage, *, after: bool) -> Passage | None:
    position = Passage.position
    stmt = select(Passage).where(Passage.kind == passage.kind, Passage.conversation_id == passage.conversation_id)
    if after:
        stmt = stmt.where(position > passage.position).order_by(position)
    else:
        stmt = stmt.where(position < passage.position).order_by(position.desc())
    return await session.scalar(stmt.limit(1))


async def _shrink(session: AsyncSession, passage: Passage) -> set[int]:
    """Take *passage* out of the parts that name it; the excerpts touched.

    The excerpts with a part ending or starting on a neighbour are touched
    too: their parts may meet once the passage between them is gone.
    """
    following = await _neighbour(session, passage, after=True)
    previous = await _neighbour(session, passage, after=False)
    neighbours = [p.id for p in (previous, following) if p is not None]
    touched = await excerpt_reads.ids_ending_on(session, [passage.id])
    if not touched:
        return await excerpt_reads.ids_ending_on(session, neighbours)
    await session.execute(
        delete(P).where(P.passage_id == passage.id, P.end_passage_id.is_(None)).execution_options(**_UNSYNCED)
    )
    if following is not None:
        await _move_starts(session, passage, following)
    if previous is not None:
        await _move_ends(session, passage, previous)
    return touched | await excerpt_reads.ids_ending_on(session, neighbours)


async def _move_starts(session: AsyncSession, passage: Passage, following: Passage) -> None:
    """Ranges starting on *passage* start on *following*; one left with that passage alone becomes a part of it."""
    alone = P.end_passage_id == following.id
    await session.execute(
        _moves()
        .where(P.passage_id == passage.id, P.end_passage_id.is_not(None))
        .values(
            passage_id=following.id,
            passage_number=following.number,
            span_start=case((and_(alone, P.span_end.is_not(None)), 0), else_=None),
            end_passage_id=case((alone, None), else_=P.end_passage_id),
            end_passage_number=case((alone, None), else_=P.end_passage_number),
        )
    )


async def _move_ends(session: AsyncSession, passage: Passage, previous: Passage) -> None:
    """Ranges ending on *passage* end on *previous*; one left with that passage alone becomes a part of it."""
    alone = P.passage_id == previous.id
    await session.execute(
        _moves()
        .where(P.end_passage_id == passage.id)
        .values(
            end_passage_id=case((alone, None), else_=literal(previous.id, P.end_passage_id.type)),
            end_passage_number=case((alone, None), else_=literal(previous.number, P.end_passage_number.type)),
            span_end=case((and_(alone, P.span_start.is_not(None)), len(previous.text)), else_=None),
        )
    )


async def _without_parts(session: AsyncSession, ids: set[int]) -> list[int]:
    if not ids:
        return []
    kept = set((await session.execute(select(P.excerpt_id).where(id_in(P.excerpt_id, sorted(ids))))).scalars())
    return sorted(ids - kept)


async def on_delete(session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:
    """Passages *passage_ids* are deleted by *actor* (still there): shrink the parts, remove emptied excerpts."""
    touched: set[int] = set()
    for passage_id in passage_ids:
        passage = await session.scalar(select(Passage).where(Passage.id == passage_id))
        if passage is not None:
            touched |= await _shrink(session, passage)
    _touch(session, touched)
    await remove(session, await _without_parts(session, touched), actor, TRIGGER_DELETE)


async def on_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    """Every passage of the conversation is deleted by *actor* (a replace import): every excerpt goes."""
    await remove(session, await excerpt_reads.ids_of_conversation(session, conversation_id), actor, TRIGGER_REPLACE)


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------


async def expire(
    session: AsyncSession, conversation_ids: Collection[int], lower: uuid.UUID | None, upper: uuid.UUID
) -> None:
    """The passages of the conversations with an id from *lower* (None: the first) to before *upper* are about to go.

    A range that reaches out of that stretch keeps the passages outside it.
    """
    mine = id_in(P.conversation_id, conversation_ids)

    def _gone(column: Any) -> ColumnElement[bool]:
        return column < upper if lower is None else and_(column >= lower, column < upper)

    starts, ends = _gone(P.passage_id), _gone(P.end_passage_id)
    touched = set(await session.scalars(select(P.excerpt_id).where(mine, or_(starts, ends)).distinct()))
    if not touched:
        return
    await session.execute(
        delete(P).where(mine, starts, or_(P.end_passage_id.is_(None), ends)).execution_options(**_UNSYNCED)
    )
    sides: tuple[tuple[Any, ColumnElement[bool], bool], ...] = (
        (P.passage_id, starts, True),
        (P.end_passage_id, ends, False),
    )
    for column, side, after in sides:
        for passage_id in list(await session.scalars(select(column).where(mine, side).distinct())):
            passage = await session.scalar(select(Passage).where(Passage.id == passage_id))
            left = await _survivor(session, passage, lower, upper, after=after) if passage is not None else None
            if passage is None or left is None:
                await session.execute(delete(P).where(mine, column == passage_id).execution_options(**_UNSYNCED))
            elif after:
                await _move_starts(session, passage, left)
            else:
                await _move_ends(session, passage, left)
    await remove(session, await _without_parts(session, touched), None, TRIGGER_RETENTION)


async def _survivor(
    session: AsyncSession, passage: Passage, lower: uuid.UUID | None, upper: uuid.UUID, *, after: bool
) -> Passage | None:
    """The nearest passage after (or before) *passage* in reading order that is not in the stretch that goes."""
    order: Any = Passage.position
    here: Any = passage.position
    if passage.position is None:  # messages are read by their times
        order, here = tuple_(Passage.occurred_at, Passage.number), (passage.occurred_at, passage.number)
    stays = Passage.id >= upper if lower is None else or_(Passage.id >= upper, Passage.id < lower)
    stmt = select(Passage).where(
        Passage.kind == passage.kind, Passage.conversation_id == passage.conversation_id, stays
    )
    found = stmt.where(order > here).order_by(order) if after else stmt.where(order < here).order_by(order.desc())
    return await session.scalar(found.limit(1))


# ---------------------------------------------------------------------------
# Settle: normalise what a change touched
# ---------------------------------------------------------------------------


async def settle(session: AsyncSession, conversation_id: int) -> None:
    """Merge the parts that now overlap or touch in the excerpts the change touched (see the module docstring)."""
    touched = session.info.pop(_TOUCHED, set())
    if touched:
        await excerpts.renormalize(session, conversation_id, touched)
