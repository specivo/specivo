"""How passage links follow transcript edits: the hooks transcript review and import call.

Registered once, on import (:func:`install`), through the conversations
facade (``register_link_hooks`` and friends, ``register_link_check``); core's
adapters (:mod:`specivo.services.conversation_ports`) import this module. Each runs in
the edit's transaction, under the owner's and the conversation's row locks.
Offsets count code points.

Links name their passages by UUID and number and have **no foreign key** to
them (the passages are in schema ``conv``): every move below sets the
numbers along with the ids, and the hooks delete what a removed passage
leaves behind. No statement here names a ``conv`` table: what a move needs of
the passages (numbers, text lengths, reading order) is read first through the
facade (``passages_by_ids``), then the links are updated with those values.

What counts as "linked" for the refusals (:func:`held_clause`): a link that
is not rejected and is not an unconfirmed link of the issue-key rule. Rule
links follow the text (they are made again from it after every change), so
they never block deleting a passage or replacing a transcript; a rule link
someone confirmed does. A link of origin ``rule`` without the issue-key
detail is not made again from the text, so it is held like any other.

A range's offsets (where its words begin in its first passage and stop in
its last, ``passage_link_extents``) follow each change like the spans of
one passage, each end on its own.

- **split** (:meth:`PassageLinkHooks.on_split`): a span with words only in
  the second part moves there, rebased; a span with words in both parts
  becomes a range of both parts from its start in the first to its end in
  the second, and a link to the whole passage a range of both parts (no
  words are lost); each end of a range on the passage goes to the part that
  holds its offset (an end without one goes to the second part, a start
  without one stays on the first); the rest stay on the first part, their
  spans clamped to its text. A link of the issue-key rule (confirmed,
  rejected or not) goes to the part that still says its key, so a rejection
  follows the words.
- **merge** (:meth:`PassageLinkHooks.on_merge`): every link keeps quoting
  exactly the words it quoted (``passage_link_extents.merged_extent``). The
  second passage's links move to the first, spans shifted and kept off the
  whitespace the join trims (a span of only that whitespace covers its
  passage's words, ``span_dropped_at`` saying when); a link to the whole of
  either passage becomes the span of that passage's words in the merged
  text (no span when they are all of it); a range starting on the second
  starts at its words, one ending on the first stops at its words; a range
  from the first to the second becomes the span of its words in the merged
  passage. Issue-key rule links stay span-less (such a rule link follows
  the text). A link the first passage already has (same type and target)
  is kept once: a link made on purpose or confirmed over a suggestion over
  a rejected one, covering both (``passage_link_extents.union``: the earlier
  start, the further end).
- **delete** (:meth:`PassageLinkHooks.has_links`): refused while the
  passage starts or ends a held link to a live target
  (``passage_link_guards.passage_has_live_links``); the links it still has
  (unconfirmed rule links, rejected links, held links to a dead target: a
  wiki page in the trash, an item of a project whose module is off) are
  deleted with it (:meth:`PassageLinkHooks.on_delete`).
- **redact** (:meth:`PassageLinkHooks.on_redact`): wiki "5. Review",
  redaction: a span wholly before the hidden range stays, one wholly after
  moves by the change in length, one that overlaps it is widened or cut to
  cover the placeholder; a range's offset inside the hidden range moves to
  the placeholder's edge, so the range covers all of it.
- **edit** (:meth:`PassageLinkHooks.on_edit`): a span whose exact words
  are still in the new text moves with them (``remap_spans``: a diff of the
  old and new text, then the quote looked for near where the diff puts it,
  whole characters only, the redaction placeholder covered whole); a span
  whose words changed is dropped and the link covers the whole passage,
  ``span_dropped_at`` saying when. A range's offset follows the word at it
  (the word its words begin with, or the word they stop after) the same way,
  and is dropped (the whole passage at that end) when that word changed. The same goes for links of every origin
  and state; rule links carry no span, and the issue-key rule runs again
  over the passage after the commit. A quote is read from the new text,
  which holds only the placeholder where something was redacted.
- **replace import**: refused with 409 ``transcript_has_links`` while the
  conversation holds a held link to a live target
  (:func:`conversation_has_links`, ``passage_link_guards.conversation_has_live_links``);
  with ``force`` (or with no such link) the passages go and all their links
  with them, held links to dead targets included and audited
  (:meth:`PassageLinkHooks.on_clear`, ``passage_link_audit``).
- **after an import or a review change**: the issue-key rule runs again
  once the transaction commits (task ``link_passages``, one per conversation
  and commit): over the whole transcript after an import, over the changed
  passages after a review change. Nothing sweeps a run lost to a broker
  that was down: the next change runs the rule again.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import Update, and_, case, exists, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.models.passage_link import RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_LLM, ORIGIN_RULE, ORIGIN_SIMILARITY
from specivo.models.user import User
from specivo.services.passage_link_extents import Extent, Merge, MergeLayout, merged_extent, union

logger = logging.getLogger(__name__)

#: Origins of links nobody made on purpose: they can be confirmed or rejected.
PENDING_ORIGINS = frozenset({ORIGIN_RULE, ORIGIN_LLM, ORIGIN_SIMILARITY})


def held_clause() -> ColumnElement[bool]:
    """Links that block a delete or a replace: not rejected, and not an unconfirmed issue-key rule link.

    True or false for every link, never NULL: ``origin`` is not nullable and
    :func:`_is_rule` is NULL-safe.
    """
    return and_(PassageLink.rejected_at.is_(None), not_(and_(_is_rule(), PassageLink.confirmed_at.is_(None))))


async def conversation_has_links(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a passage of the conversation holds a link to a live target (a replace without ``force`` is refused)."""
    # Imported when first needed: passage_link_guards imports this module.
    from specivo.services.passage_link_guards import conversation_has_live_links

    return await conversation_has_live_links(session, conversation_id)


async def _numbers(session: AsyncSession, *passage_ids: uuid.UUID) -> dict[uuid.UUID, int]:
    """The numbers of *passage_ids* (links keep them next to the ids)."""
    return {pid: ref.number for pid, ref in (await conversations.passages_by_ids(session, passage_ids)).items()}


async def _length(session: AsyncSession, passage_id: uuid.UUID) -> int:
    """The length of the passage's text in code points; the hook runs on a passage that is there."""
    ref = (await conversations.passages_by_ids(session, [passage_id])).get(passage_id)
    if ref is None:
        raise LookupError(f"passage {passage_id} is gone")
    return len(ref.text)


def _clamp_spans(passage_id: uuid.UUID, length: int) -> Update:
    """Spans of one passage, *passage_id*, cut to *length*; one left empty covers the passage, and says when."""
    start, end = func.least(PassageLink.span_start, length), func.least(PassageLink.span_end, length)
    return (
        update(PassageLink)
        .where(PassageLink.passage_id == passage_id, PassageLink.end_passage_id.is_(None), _spanned())
        .values(
            span_start=func.nullif(start, end),
            span_end=func.nullif(end, start),
            span_dropped_at=case((start >= end, func.now()), else_=PassageLink.span_dropped_at),
        )
        .execution_options(synchronize_session=False)
    )


@dataclass(frozen=True)
class _Cut:
    """A split: the first part's length, where the second part began in the old text, and its length."""

    first_length: int
    second_offset: int
    second_length: int


#: What removed held links to dead targets, as their audit row says (``passage_link_audit``).
TRIGGER_DELETE = "delete"
TRIGGER_REPLACE = "replace"


class PassageLinkHooks:
    """The link side of transcript review; see the module docstring."""

    async def has_links(self, session: AsyncSession, passage_id: uuid.UUID) -> bool:
        # Imported when first needed: passage_link_guards imports this module.
        from specivo.services.passage_link_guards import passage_has_live_links

        return await passage_has_live_links(session, passage_id)

    async def on_split(
        self, session: AsyncSession, passage_id: uuid.UUID, new_passage_id: uuid.UUID, cut: int, second_offset: int
    ) -> None:
        del cut  # the first part's own length decides: the whitespace at the cut is trimmed from both parts
        new_number = (await _numbers(session, new_passage_id))[new_passage_id]
        first_length, second_length = await _length(session, passage_id), await _length(session, new_passage_id)
        cut_at = _Cut(first_length, second_offset, second_length)
        await self._split_ranges(session, passage_id, (new_passage_id, new_number), cut_at)
        moves = update(PassageLink).execution_options(synchronize_session=False)
        mine = and_(PassageLink.passage_id == passage_id, PassageLink.end_passage_id.is_(None), not_(_is_rule()))
        # A link to the whole passage now covers both parts: a range.
        await session.execute(
            moves.where(mine, PassageLink.span_end.is_(None)).values(
                end_passage_id=new_passage_id, end_passage_number=new_number
            )
        )
        # A span with words in the second part only goes with it (the whitespace at the cut is gone).
        await session.execute(
            moves.where(mine, PassageLink.span_start >= first_length, PassageLink.span_end > second_offset).values(
                passage_id=new_passage_id,
                passage_number=new_number,
                span_start=func.greatest(PassageLink.span_start - second_offset, 0),
                span_end=PassageLink.span_end - second_offset,
            )
        )
        # A span with words in both parts: a range of both, from its start in the first to its end in the second.
        await session.execute(
            moves.where(mine, PassageLink.span_start < first_length, PassageLink.span_end > second_offset).values(
                end_passage_id=new_passage_id,
                end_passage_number=new_number,
                span_start=func.nullif(PassageLink.span_start, 0),
                span_end=func.nullif(PassageLink.span_end - second_offset, second_length),
            )
        )
        await session.execute(_clamp_spans(passage_id, first_length))
        await self._split_rule_links(session, passage_id, new_passage_id)

    async def _split_ranges(
        self,
        session: AsyncSession,
        passage_id: uuid.UUID,
        second: tuple[uuid.UUID, int],
        cut: _Cut,
    ) -> None:
        """Ranges starting or ending on the split passage: each end goes to the part that holds its offset.

        An end without an offset (the passage's end) goes to the second part; a start without one (its start)
        stays on the first. An offset in the whitespace at the cut keeps to the words next to it; an end at its
        part's own end is stored as none.
        """
        moves = update(PassageLink).execution_options(synchronize_session=False)
        ending = PassageLink.end_passage_id == passage_id
        await session.execute(
            moves.where(ending, or_(PassageLink.span_end.is_(None), PassageLink.span_end > cut.second_offset)).values(
                end_passage_id=second[0],
                end_passage_number=second[1],
                span_end=func.nullif(PassageLink.span_end - cut.second_offset, cut.second_length),
            )
        )
        await session.execute(moves.where(ending, PassageLink.span_end >= cut.first_length).values(span_end=None))
        starting = and_(PassageLink.passage_id == passage_id, PassageLink.end_passage_id.is_not(None))
        await session.execute(
            moves.where(starting, PassageLink.span_start >= cut.first_length).values(
                passage_id=second[0],
                passage_number=second[1],
                span_start=func.nullif(func.greatest(PassageLink.span_start - cut.second_offset, 0), 0),
            )
        )

    async def _split_rule_links(self, session: AsyncSession, passage_id: uuid.UUID, new_passage_id: uuid.UUID) -> None:
        """A rule link (also a confirmed or rejected one) goes to the part that still says its key."""
        from specivo.services.passage_link_rules import issue_ids_in

        links = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(PassageLink.passage_id == passage_id, _is_rule())
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if not links:
            return
        parts = {
            pid: (ref.project_id, ref.text, ref.number)
            for pid, ref in (await conversations.passages_by_ids(session, (passage_id, new_passage_id))).items()
        }
        first = await issue_ids_in(session, parts[passage_id][0], parts[passage_id][1])
        second = await issue_ids_in(session, parts[new_passage_id][0], parts[new_passage_id][1])
        for link in links:
            if link.target_issue_id in second and link.target_issue_id not in first:
                taken = await session.scalar(
                    select(
                        exists().where(
                            PassageLink.passage_id == new_passage_id,
                            PassageLink.link_type == link.link_type,
                            PassageLink.target_issue_id == link.target_issue_id,
                        )
                    )
                )
                if not taken:
                    link.passage_id = new_passage_id
                    link.passage_number = parts[new_passage_id][2]
        await session.flush()

    async def on_merge(self, session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, shift: int) -> None:
        refs = await conversations.passages_by_ids(session, (first_id, second_id))
        merge = Merge(first_id, second_id, MergeLayout.of(refs[first_id].text, refs[second_id].text, shift))
        both = (first_id, second_id)
        rows = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(or_(PassageLink.passage_id.in_(both), PassageLink.end_passage_id.in_(both)))
                    .order_by(PassageLink.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        placed = {row.id: merged_extent(_extent(row), merge, follows_text=_is_rule_link(row)) for row in rows}
        await self._fold_duplicates(session, rows, placed, merge)
        kept = [row for row in rows if row.id in placed]
        # A fold may give a link the end of the one it took in: that passage's number goes with it.
        ends = {
            end
            for r in kept
            if (end := placed[r.id].end_passage_id) is not None and end not in (first_id, r.end_passage_id)
        }
        numbers = {first_id: refs[first_id].number, **(await _numbers(session, *ends) if ends else {})}
        for row in kept:
            _write(row, placed[row.id], numbers)
        await session.flush()

    async def _fold_duplicates(
        self, session: AsyncSession, rows: Sequence[PassageLink], placed: dict[int, Extent], merge: Merge
    ) -> None:
        """Of two links with the same type and target on the merged passage, keep one (see the module docstring).

        The dropped one leaves *placed*; the kept one covers the words of both.
        """
        firsts = {_key(r): r for r in rows if r.passage_id == merge.first}
        for second in (r for r in rows if r.passage_id == merge.second):
            first = firsts.get(_key(second))
            if first is None:
                continue
            keep, drop = (second, first) if _rank(second) > _rank(first) else (first, second)
            further = await _further_end(session, placed[keep.id].end_passage_id, placed[drop.id].end_passage_id)
            placed[keep.id] = union(placed[keep.id], placed.pop(drop.id), merge, further)
            await session.delete(drop)
        # Gone before the kept links move onto the merged passage (one link per passage, type and target).
        await session.flush()

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:
        delta = length - (end - start)
        spans = update(PassageLink).execution_options(synchronize_session=False)
        on_passage = and_(PassageLink.passage_id == passage_id, PassageLink.end_passage_id.is_(None), _spanned())
        # Overlapping it: widened or cut to cover the placeholder, never into text that is gone. First, so a
        # span moved below by a shrinking change is not taken for an overlapping one.
        await session.execute(
            spans.where(on_passage, PassageLink.span_start < end, PassageLink.span_end > start).values(
                span_start=func.least(PassageLink.span_start, start),
                span_end=func.greatest(PassageLink.span_end + delta, start + length),
            )
        )
        # Wholly after the hidden range: moved by the change in length.
        await session.execute(
            spans.where(on_passage, PassageLink.span_start >= end).values(
                span_start=PassageLink.span_start + delta, span_end=PassageLink.span_end + delta
            )
        )
        # The ends of ranges on the passage: an offset in the hidden range moves to the placeholder's edge
        # (so the range covers all of it), one after it moves by the change in length.
        # A start at the passage's start, or an end at its end, is stored as none (the whole passage there).
        offset = PassageLink.span_start
        await session.execute(
            spans.where(
                PassageLink.passage_id == passage_id, PassageLink.end_passage_id.is_not(None), offset > start
            ).values(span_start=func.nullif(case((offset >= end, offset + delta), else_=start), 0))
        )
        offset, new_length = PassageLink.span_end, await _length(session, passage_id)
        await session.execute(
            spans.where(PassageLink.end_passage_id == passage_id, offset > start).values(
                span_end=func.nullif(case((offset >= end, offset + delta), else_=start + length), new_length)
            )
        )

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:
        links = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(
                        or_(
                            and_(PassageLink.passage_id == passage_id, PassageLink.span_start.is_not(None)),
                            and_(PassageLink.end_passage_id == passage_id, PassageLink.span_end.is_not(None)),
                        )
                    )
                    .order_by(PassageLink.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if not links:
            return
        # The words each link quotes from this passage: its span, or the part of it a range takes in.
        quoted = [_words_on(link, passage_id, old_text) for link in links]
        spans = conversations.remap_spans(old_text, new_text, quoted, (conversations.REDACTED_PLACEHOLDER,))
        for link, span in zip(links, spans, strict=True):
            _follow_edit(link, passage_id, span, len(new_text))
        await session.flush()

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[uuid.UUID], actor: User) -> None:
        ids = list(passage_ids)
        if ids:
            scope = or_(PassageLink.passage_id.in_(ids), PassageLink.end_passage_id.in_(ids))
            await _drop(session, actor, scope, TRIGGER_DELETE)

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:
        await _drop(session, actor, PassageLink.conversation_id == conversation_id, TRIGGER_REPLACE)


async def _drop(session: AsyncSession, actor: User, scope: ColumnElement[bool], trigger: str) -> None:
    """Delete the links of *scope*; the held ones to dead targets are audited (``passage_link_audit``)."""
    # Imported when first needed: passage_link_audit imports passage_link_guards, which imports this module.
    from specivo.services import passage_link_audit

    dropped = await passage_link_audit.delete_links(session, scope)
    await passage_link_audit.audit_dropped(session, actor, dropped, trigger)


def _words_on(link: PassageLink, passage_id: uuid.UUID, text: str) -> tuple[int, int]:
    """The words of the old *text* that hold *link* in place: its span, or the word at a range's offset.

    A range's start is held by the word it begins with, its end by the word it stops after, so an edit
    elsewhere in the passage leaves the offset where its words are.
    """
    if link.end_passage_id is None:
        # The query keeps links with a span; the check constraint sets both ends of one passage's span together.
        return (link.span_start or 0, link.span_end or 0)
    if link.passage_id == passage_id:
        start = link.span_start or 0
        return (start, _word_end(text, start))
    end = link.span_end or 0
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


def _follow_edit(link: PassageLink, passage_id: uuid.UUID, span: tuple[int, int] | None, length: int) -> None:
    """Set *link*'s offsets in the edited passage (now *length* long) to *span*; None gives them up.

    A range's start at the passage's start, or end at its end, is stored as none.
    """
    if link.end_passage_id is None:
        link.span_start, link.span_end = span if span is not None else (None, None)
    elif link.passage_id == passage_id:
        link.span_start = (span[0] or None) if span is not None else None
    else:
        link.span_end = span[1] if span is not None and span[1] < length else None
    if span is None:
        # The transaction's time, as in _clamp_spans.
        link.span_dropped_at = func.now()


def _extent(link: PassageLink) -> Extent:
    return Extent(link.passage_id, link.span_start, link.end_passage_id, link.span_end)


def _write(link: PassageLink, extent: Extent, numbers: dict[uuid.UUID, int]) -> None:
    """Store *extent* on *link*; a passage it moves to takes its number from *numbers*, one it keeps its own."""
    if extent.passage_id != link.passage_id:
        link.passage_id, link.passage_number = extent.passage_id, numbers[extent.passage_id]
    if extent.end_passage_id is None:
        link.end_passage_id = link.end_passage_number = None
    elif extent.end_passage_id != link.end_passage_id:
        link.end_passage_id, link.end_passage_number = extent.end_passage_id, numbers[extent.end_passage_id]
    link.span_start, link.span_end = extent.start, extent.end
    if extent.dropped:
        link.span_dropped_at = func.now()


def _spanned() -> ColumnElement[bool]:
    """Links with a start offset; callers add ``end_passage_id IS NULL`` for spans of one passage."""
    return PassageLink.span_start.is_not(None)


def _is_rule() -> ColumnElement[bool]:
    """Links of the issue-key rule, as :func:`_is_rule_link`; never NULL (``origin_detail`` is nullable).

    A plain ``=`` would make it NULL for a rule link without a detail, and
    :func:`held_clause` with it: the link would be neither held nor not held.
    Such a link is not the issue-key rule's, so nothing makes it again from
    the text: it is held unless rejected, like a link made on purpose.
    """
    return and_(PassageLink.origin == ORIGIN_RULE, PassageLink.origin_detail.is_not_distinct_from(RULE_ISSUE_KEY))


def _rank(link: PassageLink) -> int:
    """Which of two folded links to keep: one made on purpose or confirmed, then a suggestion, then a rejected one."""
    if link.rejected_at is not None:
        return 0
    if link.origin in PENDING_ORIGINS and link.confirmed_at is None:
        return 1
    return 2


async def _further_end(session: AsyncSession, *ends: uuid.UUID | None) -> uuid.UUID | None:
    """Of the range ends given, the one furthest in reading order; None when fewer than two differ."""
    present = sorted({end for end in ends if end is not None})
    if len(present) < 2:
        return present[0] if present else None
    refs = (await conversations.passages_by_ids(session, present)).values()
    placed = [ref for ref in refs if ref.position is not None]
    return max(placed, key=lambda ref: ref.position or 0).id if placed else None


def _key(link: PassageLink) -> tuple[str, int | None, int | None]:
    return (link.link_type, link.target_issue_id, link.target_wiki_page_id)


def _is_rule_link(link: PassageLink) -> bool:
    return link.origin == ORIGIN_RULE and link.origin_detail == RULE_ISSUE_KEY


# ---------------------------------------------------------------------------
# The issue-key rule after a change
# ---------------------------------------------------------------------------

_PENDING_KEY = "specivo:passage_link_rules"
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="passage-links")


#: A queued rule run: the conversation, and its changed passages (None: all of them, after an import).
RuleRun = tuple[int, tuple[uuid.UUID, ...] | None]


def _merged(runs: list[RuleRun]) -> dict[int, tuple[uuid.UUID, ...] | None]:
    """One run per conversation: all its passages when any run asks for all, else the union of the passages."""
    merged: dict[int, set[uuid.UUID] | None] = {}
    for conversation_id, passage_ids in runs:
        if passage_ids is None or (conversation_id in merged and merged[conversation_id] is None):
            merged[conversation_id] = None
        else:
            merged.setdefault(conversation_id, set()).update(passage_ids)  # type: ignore[union-attr]
    return {cid: (tuple(sorted(ids)) if ids is not None else None) for cid, ids in merged.items()}


def queue_rule_runs(runs: list[RuleRun]) -> int:
    """Queue ``link_passages`` once per conversation; how many went. Never raises (a later change queues it again)."""
    from specivo.tasks.meetings import link_passages

    queued = 0
    for conversation_id, passage_ids in sorted(_merged(runs).items()):
        args = [conversation_id] if passage_ids is None else [conversation_id, [str(pid) for pid in passage_ids]]
        try:
            link_passages.apply_async(args=args, retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything
            logger.warning(
                "Could not queue the passage link rule of conversation %d (%s)", conversation_id, type(exc).__name__
            )
            continue
        queued += 1
    return queued


def _queue_committed(runs: list[RuleRun]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_rule_runs, runs)


_pending: AfterCommitQueue[RuleRun] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def pending_rule_runs(session: AsyncSession) -> list[RuleRun]:
    """The rule runs the session's transaction queues when it commits (tests)."""
    return _pending.pending(session)


async def _after_change(
    session: AsyncSession, conversation_id: int, changed: Sequence[uuid.UUID], _removed: Sequence[uuid.UUID] = ()
) -> None:
    if changed:
        _pending.append(session, (conversation_id, tuple(changed)))


async def _after_import(session: AsyncSession, conversation_id: int) -> None:
    _pending.append(session, (conversation_id, None))


async def _refuse_forced_clear(session: AsyncSession, conversation_id: int, actor: User) -> None:
    """``passage_link_guards.refuse_forced_clear``, imported when first needed (it imports this module)."""
    from specivo.services.passage_link_guards import refuse_forced_clear

    await refuse_forced_clear(session, conversation_id, actor)


_hooks = PassageLinkHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    conversations.register_link_hooks(_hooks)
    conversations.register_reindex(_after_change)
    conversations.register_imported(_after_import)
    conversations.register_link_check(conversation_has_links)
    conversations.register_forced_clear_check(_refuse_forced_clear)


install()
