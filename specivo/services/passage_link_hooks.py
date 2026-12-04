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

- **split** (:meth:`PassageLinkHooks.on_split`): a span with words only in
  the second part moves there, rebased; a span with words in both parts,
  and a link to the whole passage, become a range of both parts (no words
  are lost); a range that ended on the passage ends on the second part; the
  rest stay on the first part, their spans clamped to its text. A link of
  the issue-key rule (confirmed, rejected or not) goes to the part that
  still says its key, so a rejection follows the words.
- **merge** (:meth:`PassageLinkHooks.on_merge`): every link keeps quoting
  the words it quoted. The second passage's links move to the first, spans
  shifted and kept off the whitespace the join trims (a span of only that
  whitespace covers its passage's words, ``span_dropped_at`` saying when);
  a link to the whole of either passage becomes the span of that
  passage's words in the merged text (no span when they are all of it); a
  range from the first to the second becomes the first passage alone; a
  range ending on the second ends on the first. Ranges and issue-key rule
  links stay span-less (a range is whole passages; such a rule link follows
  the text). A link the first passage already has (same type and target) is
  kept once: a link made on purpose or confirmed over a suggestion over a
  rejected one, covering both (the union of their words, the further end
  when either was a range).
- **delete** (:meth:`PassageLinkHooks.has_links`): refused while the
  passage starts or ends a held link to a live target
  (``passage_link_guards.passage_has_live_links``); the links it still has
  (unconfirmed rule links, rejected links, held links to a dead target: a
  wiki page in the trash, an item of a project whose module is off) are
  deleted with it (:meth:`PassageLinkHooks.on_delete`).
- **redact** (:meth:`PassageLinkHooks.on_redact`): wiki "5. Review",
  redaction: a span wholly before the hidden range stays, one wholly after
  moves by the change in length, one that overlaps it is widened or cut to
  cover the placeholder.
- **edit** (:meth:`PassageLinkHooks.on_edit`): a span whose exact words
  are still in the new text moves with them (``remap_spans``: a diff of the
  old and new text, then the quote looked for near where the diff puts it,
  whole characters only, the redaction placeholder covered whole); a span
  whose words changed is dropped and the link covers the whole passage,
  ``span_dropped_at`` saying when. The same goes for links of every origin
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
    """Spans of *passage_id* cut to *length*, its text's; one left empty becomes the whole passage, and says when."""
    start, end = func.least(PassageLink.span_start, length), func.least(PassageLink.span_end, length)
    return (
        update(PassageLink)
        .where(PassageLink.passage_id == passage_id, PassageLink.span_end.is_not(None))
        .values(
            span_start=func.nullif(start, end),
            span_end=func.nullif(end, start),
            span_dropped_at=case((start >= end, func.now()), else_=PassageLink.span_dropped_at),
        )
        .execution_options(synchronize_session=False)
    )


def _skip_lead(passage_id: uuid.UUID, lead: int) -> Update:
    """Spans of *passage_id* moved off its first *lead* code points (whitespace); one left empty drops its span."""
    empty = PassageLink.span_end <= lead
    return (
        update(PassageLink)
        .where(PassageLink.passage_id == passage_id, PassageLink.span_end.is_not(None))
        .values(
            span_start=case((empty, None), else_=func.greatest(PassageLink.span_start, lead)),
            span_end=case((empty, None), else_=PassageLink.span_end),
            span_dropped_at=case((empty, func.now()), else_=PassageLink.span_dropped_at),
        )
        .execution_options(synchronize_session=False)
    )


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
        moves = update(PassageLink).execution_options(synchronize_session=False)
        mine = and_(PassageLink.passage_id == passage_id, not_(_is_rule()))
        first_length = await _length(session, passage_id)
        # A link to the whole passage now covers both parts: a range.
        await session.execute(
            moves.where(mine, PassageLink.span_end.is_(None), PassageLink.end_passage_id.is_(None)).values(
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
        # A span with words in both parts covers both: a range, so none of its words is lost.
        await session.execute(
            moves.where(mine, PassageLink.span_start < first_length, PassageLink.span_end > second_offset).values(
                end_passage_id=new_passage_id, end_passage_number=new_number, span_start=None, span_end=None
            )
        )
        # A range that ended on the passage ends on its second part now.
        await session.execute(
            moves.where(PassageLink.end_passage_id == passage_id).values(
                end_passage_id=new_passage_id, end_passage_number=new_number
            )
        )
        await session.execute(_clamp_spans(passage_id, first_length))
        await self._split_rule_links(session, passage_id, new_passage_id)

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
        layout = _MergeLayout.of(refs[first_id].text, refs[second_id].text, shift)
        first_number = refs[first_id].number
        moves = update(PassageLink).execution_options(synchronize_session=False)
        await self._keep_to_words(session, first_id, second_id, layout)
        await self._fold_duplicates(session, first_id, second_id, layout)
        onto_first = {"passage_id": first_id, "passage_number": first_number}
        await session.execute(
            moves.where(PassageLink.passage_id == second_id, PassageLink.span_end.is_not(None)).values(
                **onto_first, span_start=PassageLink.span_start + shift, span_end=PassageLink.span_end + shift
            )
        )
        second_words = {} if layout.second is None else {"span_start": layout.second[0], "span_end": layout.second[1]}
        await session.execute(
            moves.where(PassageLink.passage_id == second_id, _whole_passage()).values(**onto_first, **second_words)
        )
        # The rest of the second's links (ranges, rule links) move as they are.
        await session.execute(moves.where(PassageLink.passage_id == second_id).values(**onto_first))
        # A range of the two passages is the merged passage alone; one ending on the second ends on the first.
        await session.execute(
            moves.where(PassageLink.passage_id == first_id, PassageLink.end_passage_id == second_id).values(
                end_passage_id=None, end_passage_number=None
            )
        )
        await session.execute(
            moves.where(PassageLink.end_passage_id == second_id).values(
                end_passage_id=first_id, end_passage_number=first_number
            )
        )

    async def _keep_to_words(
        self, session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, layout: _MergeLayout
    ) -> None:
        """Before the fold and the moves: spans kept off the whitespace the merge trims, whole-first links spanned.

        A span of only that whitespace has no words left: the link covers its passage's words and says when. A
        link to the whole first passage gets the span of its words last, so a link the fold leaves on the merged
        passage without a span (it quotes all of it) is not taken for one.
        """
        if layout.first_end < layout.first_length:
            await session.execute(_clamp_spans(first_id, layout.first_end))
        if layout.lead:
            await session.execute(_skip_lead(second_id, layout.lead))
        if layout.first is not None:
            await session.execute(
                update(PassageLink)
                .where(PassageLink.passage_id == first_id, _whole_passage())
                .values(span_start=layout.first[0], span_end=layout.first[1])
                .execution_options(synchronize_session=False)
            )

    async def _fold_duplicates(
        self, session: AsyncSession, first_id: uuid.UUID, second_id: uuid.UUID, layout: _MergeLayout
    ) -> None:
        """Before the move: of two links with the same type and target, keep one (see the module docstring)."""
        rows = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(PassageLink.passage_id.in_((first_id, second_id)))
                    .order_by(PassageLink.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        firsts = {_key(r): r for r in rows if r.passage_id == first_id}
        for second in (r for r in rows if r.passage_id == second_id):
            first = firsts.get(_key(second))
            if first is None:
                continue
            keep, drop = (second, first) if _rank(second) > _rank(first) else (first, second)
            span = layout.union(layout.words(first, on_second=False), layout.words(second, on_second=True))
            end = await _further_end(session, first.end_passage_id, second.end_passage_id)
            await session.delete(drop)
            await session.flush()
            # Moved here already (and rebased), so the caller's move of the second passage's links skips it.
            await _place(session, keep, first_id, end, span)

    async def on_redact(self, session: AsyncSession, passage_id: uuid.UUID, start: int, end: int, length: int) -> None:
        delta = length - (end - start)
        spans = update(PassageLink).execution_options(synchronize_session=False)
        on_passage = and_(PassageLink.passage_id == passage_id, PassageLink.span_end.is_not(None))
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

    async def on_edit(self, session: AsyncSession, passage_id: uuid.UUID, old_text: str, new_text: str) -> None:
        links = list(
            (
                await session.execute(
                    select(PassageLink)
                    .where(PassageLink.passage_id == passage_id, PassageLink.span_end.is_not(None))
                    .order_by(PassageLink.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if not links:
            return
        # The query keeps links with a span; the check constraint sets both ends together.
        spans = conversations.remap_spans(
            old_text,
            new_text,
            [(link.span_start or 0, link.span_end or 0) for link in links],
            (conversations.REDACTED_PLACEHOLDER,),
        )
        for link, span in zip(links, spans, strict=True):
            if span is None:
                link.span_start = link.span_end = None
                # The transaction's time, as in _clamp_spans.
                link.span_dropped_at = func.now()
            else:
                link.span_start, link.span_end = span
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


async def _place(
    session: AsyncSession,
    link: PassageLink,
    passage_id: uuid.UUID,
    end: uuid.UUID | None,
    span: tuple[int | None, int | None],
) -> None:
    """Put *link* on *passage_id*: a range to *end* (no span), or *span* of it; the numbers go with the ids."""
    numbers = await _numbers(session, passage_id, *([end] if end is not None else []))
    link.passage_id, link.passage_number = passage_id, numbers[passage_id]
    link.end_passage_id, link.end_passage_number = end, numbers.get(end) if end is not None else None
    link.span_start, link.span_end = (None, None) if end is not None else span
    await session.flush()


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
    """Of the range ends given, the one furthest in reading order; None when neither is a range."""
    present = [end for end in ends if end is not None]
    if len(present) < 2:
        return present[0] if present else None
    refs = (await conversations.passages_by_ids(session, present)).values()
    placed = [ref for ref in refs if ref.position is not None]
    return max(placed, key=lambda ref: ref.position or 0).id if placed else None


def _key(link: PassageLink) -> tuple[str, int | None, int | None]:
    return (link.link_type, link.target_issue_id, link.target_wiki_page_id)


def _whole_passage() -> ColumnElement[bool]:
    """Links to a whole passage that take a span on a merge: no span, no range, not an issue-key rule link."""
    return and_(PassageLink.span_end.is_(None), PassageLink.end_passage_id.is_(None), not_(_is_rule()))


Span = tuple[int, int]


@dataclass(frozen=True)
class _MergeLayout:
    """Where each passage's words are in the merged text (``join_texts``), in code points.

    ``first`` and ``second`` are None when that passage's words are the whole
    merged text (or it has none): a link to it then stays span-less. The merge
    trims the first passage's text after ``first_end`` and the second's first
    ``lead`` code points (whitespace).
    """

    shift: int
    length: int
    first: Span | None
    second: Span | None
    first_end: int
    first_length: int
    lead: int

    @classmethod
    def of(cls, first_text: str, second_text: str, shift: int) -> _MergeLayout:
        length = shift + len(second_text)
        lead = len(second_text) - len(second_text.lstrip())
        first_end = len(first_text.rstrip())
        first, second = cls._part((0, first_end), length), cls._part((shift + lead, length), length)
        return cls(shift, length, first, second, first_end, len(first_text), lead)

    @staticmethod
    def _part(span: Span, length: int) -> Span | None:
        start, end = span
        return None if end <= start or (start, end) == (0, length) else span

    def words(self, link: PassageLink, *, on_second: bool) -> Span | None:
        """The words *link* quotes as a span of the merged text; None for all of it (spans kept to words first)."""
        if link.span_start is not None and link.span_end is not None:
            offset = self.shift if on_second else 0
            return (link.span_start + offset, link.span_end + offset)
        if link.end_passage_id is not None or _is_rule_link(link):
            return None
        return self.second if on_second else self.first

    def union(self, *spans: Span | None) -> tuple[int | None, int | None]:
        """The smallest span covering all *spans*; no span when any is None or it covers the merged text."""
        present = [span for span in spans if span is not None]
        if len(present) < len(spans):
            return (None, None)
        covered = (min(s for s, _e in present), max(e for _s, e in present))
        return (None, None) if self._part(covered, self.length) is None else covered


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
