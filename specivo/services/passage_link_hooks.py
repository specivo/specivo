"""How passage links follow transcript edits: the hooks transcript review and import call.

Registered once, on import (:func:`install`), with
:mod:`specivo.services.passage_hooks` and
:func:`specivo.services.transcript_service.register_link_check`. Each runs in
the edit's transaction, under the meeting's row lock. Offsets count code
points.

What counts as "linked" for the refusals (:func:`held_clause`): a link that
is not rejected and is not an unconfirmed link of the issue-key rule. Rule
links follow the text (they are made again from it after every change), so
they never block deleting a passage or replacing a transcript; a rule link
someone confirmed does.

- **split** (:meth:`PassageLinkHooks.on_split`): a span with words only in
  the second part moves there, rebased; a span with words in both parts,
  and a link to the whole passage, become a range of both parts (no words
  are lost); a range that ended on the passage ends on the second part; the
  rest stay on the first part, their spans clamped to its text. A link of
  the issue-key rule (confirmed, rejected or not) goes to the part that
  still says its key, so a rejection follows the words.
- **merge** (:meth:`PassageLinkHooks.on_merge`): the second passage's links
  move to the first, spans shifted; a range from the first to the second
  becomes the first passage alone; a range ending on the second ends on the
  first. A link the first passage already has (same type and target) is
  kept once: a link made on purpose or confirmed over a suggestion over a
  rejected one, covering both (the union of the spans, no span when either
  had none, the further end when either was a range).
- **delete** (:meth:`PassageLinkHooks.has_links`): refused while the
  passage starts or ends a held link.
- **redact** (:meth:`PassageLinkHooks.on_redact`): wiki "5. Review",
  redaction: a span wholly before the hidden range stays, one wholly after
  moves by the change in length, one that overlaps it is widened or cut to
  cover the placeholder.
- **replace import**: refused with 409 ``transcript_has_links`` while the
  meeting holds a held link (:func:`meeting_has_links`); with ``force`` the
  passages go and their links with them (``CASCADE``).
- **after an import or a review change**: the issue-key rule runs again
  once the transaction commits (task ``link_passages``, one per meeting and
  commit): over the whole meeting after an import, over the changed
  passages after a review change. Nothing sweeps a run lost to a broker
  that was down: the meeting's next change runs the rule again.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import Update, and_, exists, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.after_commit import AfterCommitQueue
from specivo.models.passage import Passage
from specivo.models.passage_link import RULE_ISSUE_KEY, PassageLink
from specivo.models.provenance import ORIGIN_LLM, ORIGIN_RULE, ORIGIN_SIMILARITY
from specivo.services import passage_hooks

logger = logging.getLogger(__name__)

#: Origins of links nobody made on purpose: they can be confirmed or rejected.
PENDING_ORIGINS = frozenset({ORIGIN_RULE, ORIGIN_LLM, ORIGIN_SIMILARITY})


def held_clause() -> ColumnElement[bool]:
    """Links that block a delete or a replace: not rejected, and not an unconfirmed rule link."""
    return and_(PassageLink.rejected_at.is_(None), not_(and_(_is_rule(), PassageLink.confirmed_at.is_(None))))


async def meeting_has_links(session: AsyncSession, meeting_id: int) -> bool:
    """Whether any passage of the meeting carries a held link (a replace import is then refused)."""
    return bool(await session.scalar(select(exists().where(PassageLink.meeting_id == meeting_id, held_clause()))))


def _clamp_spans(passage_id: int) -> Update:
    """Spans of *passage_id* cut to the end of its text; a span left empty becomes the whole passage."""
    length = select(func.char_length(Passage.text)).where(Passage.id == passage_id).scalar_subquery()
    start, end = func.least(PassageLink.span_start, length), func.least(PassageLink.span_end, length)
    return (
        update(PassageLink)
        .where(PassageLink.passage_id == passage_id, PassageLink.span_end.is_not(None))
        .values(span_start=func.nullif(start, end), span_end=func.nullif(end, start))
        .execution_options(synchronize_session=False)
    )


class PassageLinkHooks:
    """The link side of transcript review; see the module docstring."""

    async def has_links(self, session: AsyncSession, passage_id: int) -> bool:
        return bool(
            await session.scalar(
                select(
                    exists().where(
                        or_(PassageLink.passage_id == passage_id, PassageLink.end_passage_id == passage_id),
                        held_clause(),
                    )
                )
            )
        )

    async def on_split(
        self, session: AsyncSession, passage_id: int, new_passage_id: int, cut: int, second_offset: int
    ) -> None:
        del cut  # the first part's own length decides: the whitespace at the cut is trimmed from both parts
        moves = update(PassageLink).execution_options(synchronize_session=False)
        mine = and_(PassageLink.passage_id == passage_id, not_(_is_rule()))
        first_length = select(func.char_length(Passage.text)).where(Passage.id == passage_id).scalar_subquery()
        # A link to the whole passage now covers both parts: a range.
        await session.execute(
            moves.where(mine, PassageLink.span_end.is_(None), PassageLink.end_passage_id.is_(None)).values(
                end_passage_id=new_passage_id
            )
        )
        # A span with words in the second part only goes with it (the whitespace at the cut is gone).
        await session.execute(
            moves.where(mine, PassageLink.span_start >= first_length, PassageLink.span_end > second_offset).values(
                passage_id=new_passage_id,
                span_start=func.greatest(PassageLink.span_start - second_offset, 0),
                span_end=PassageLink.span_end - second_offset,
            )
        )
        # A span with words in both parts covers both: a range, so none of its words is lost.
        await session.execute(
            moves.where(mine, PassageLink.span_start < first_length, PassageLink.span_end > second_offset).values(
                end_passage_id=new_passage_id, span_start=None, span_end=None
            )
        )
        # A range that ended on the passage ends on its second part now.
        await session.execute(
            moves.where(PassageLink.end_passage_id == passage_id).values(end_passage_id=new_passage_id)
        )
        await session.execute(_clamp_spans(passage_id))
        await self._split_rule_links(session, passage_id, new_passage_id)

    async def _split_rule_links(self, session: AsyncSession, passage_id: int, new_passage_id: int) -> None:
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
            pid: (meeting_id, text)
            for pid, meeting_id, text in await session.execute(
                select(Passage.id, Passage.meeting_id, Passage.text).where(Passage.id.in_((passage_id, new_passage_id)))
            )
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
        await session.flush()

    async def on_merge(self, session: AsyncSession, first_id: int, second_id: int, shift: int) -> None:
        await self._fold_duplicates(session, first_id, second_id, shift)
        moves = update(PassageLink).execution_options(synchronize_session=False)
        await session.execute(
            moves.where(PassageLink.passage_id == second_id).values(
                passage_id=first_id,
                span_start=func.greatest(PassageLink.span_start + shift, 0),
                span_end=PassageLink.span_end + shift,
            )
        )
        # A range of the two passages is the merged passage alone; one ending on the second ends on the first.
        await session.execute(
            moves.where(PassageLink.passage_id == first_id, PassageLink.end_passage_id == second_id).values(
                end_passage_id=None
            )
        )
        await session.execute(moves.where(PassageLink.end_passage_id == second_id).values(end_passage_id=first_id))

    async def _fold_duplicates(self, session: AsyncSession, first_id: int, second_id: int, shift: int) -> None:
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
            span = _union([_shifted(first, 0), _shifted(second, shift)])
            end = await _further_end(session, first.end_passage_id, second.end_passage_id)
            await session.delete(drop)
            await session.flush()
            # Moved here already (and rebased), so the caller's move of the second passage's links skips it.
            keep.passage_id = first_id
            keep.end_passage_id = end
            keep.span_start, keep.span_end = (None, None) if end is not None else span
            await session.flush()

    async def on_redact(self, session: AsyncSession, passage_id: int, start: int, end: int, length: int) -> None:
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


def _is_rule() -> ColumnElement[bool]:
    return and_(PassageLink.origin == ORIGIN_RULE, PassageLink.origin_detail == RULE_ISSUE_KEY)


def _rank(link: PassageLink) -> int:
    """Which of two folded links to keep: one made on purpose or confirmed, then a suggestion, then a rejected one."""
    if link.rejected_at is not None:
        return 0
    if link.origin in PENDING_ORIGINS and link.confirmed_at is None:
        return 1
    return 2


async def _further_end(session: AsyncSession, *ends: int | None) -> int | None:
    """Of the range ends given, the one furthest in reading order; None when neither is a range."""
    present = [end for end in ends if end is not None]
    if len(present) < 2:
        return present[0] if present else None
    return await session.scalar(
        select(Passage.id).where(Passage.id.in_(present)).order_by(Passage.position.desc()).limit(1)
    )


def _key(link: PassageLink) -> tuple[str, int | None, int | None]:
    return (link.link_type, link.target_issue_id, link.target_wiki_page_id)


def _shifted(link: PassageLink, shift: int) -> tuple[int, int] | None:
    if link.span_start is None or link.span_end is None:
        return None
    return (max(link.span_start + shift, 0), link.span_end + shift)


def _union(spans: list[tuple[int, int] | None]) -> tuple[int | None, int | None]:
    """The smallest span covering all *spans*; no span (the whole passage) when any is None."""
    if any(span is None for span in spans):
        return (None, None)
    present = [span for span in spans if span is not None]
    return (min(s for s, _e in present), max(e for _s, e in present))


# ---------------------------------------------------------------------------
# The issue-key rule after a change
# ---------------------------------------------------------------------------

_PENDING_KEY = "specivo:passage_link_rules"
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="passage-links")


#: A queued rule run: the meeting, and its changed passages (None: all of them, after an import).
RuleRun = tuple[int, tuple[int, ...] | None]


def _merged(runs: list[RuleRun]) -> dict[int, tuple[int, ...] | None]:
    """One run per meeting: all its passages when any run asks for all, else the union of the passages."""
    merged: dict[int, set[int] | None] = {}
    for meeting_id, passage_ids in runs:
        if passage_ids is None or (meeting_id in merged and merged[meeting_id] is None):
            merged[meeting_id] = None
        else:
            merged.setdefault(meeting_id, set()).update(passage_ids)  # type: ignore[union-attr]
    return {mid: (tuple(sorted(ids)) if ids is not None else None) for mid, ids in merged.items()}


def queue_rule_runs(runs: list[RuleRun]) -> int:
    """Queue ``link_passages`` once per meeting; how many went. Never raises (a later change queues it again)."""
    from specivo.tasks.meetings import link_passages

    queued = 0
    for meeting_id, passage_ids in sorted(_merged(runs).items()):
        args = [meeting_id] if passage_ids is None else [meeting_id, list(passage_ids)]
        try:
            link_passages.apply_async(args=args, retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything
            logger.warning("Could not queue the passage link rule of meeting %d (%s)", meeting_id, type(exc).__name__)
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
    session: AsyncSession, meeting_id: int, changed: Sequence[int], _removed: Sequence[int] = ()
) -> None:
    if changed:
        _pending.append(session, (meeting_id, tuple(changed)))


async def _after_import(session: AsyncSession, meeting_id: int) -> None:
    _pending.append(session, (meeting_id, None))


_hooks = PassageLinkHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    from specivo.services import transcript_service

    passage_hooks.register_link_hooks(_hooks)
    passage_hooks.register_reindex(_after_change)
    passage_hooks.register_imported(_after_import)
    transcript_service.register_link_check(meeting_has_links)


install()
