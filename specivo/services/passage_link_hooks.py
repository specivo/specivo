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

- **split** (:meth:`PassageLinkHooks.on_split`): a span that starts at or
  after the cut moves to the second part, rebased; a span across the cut
  becomes a range of both parts (no words of it are lost); a range that
  ended on the passage now ends on the second part; links without a span
  stay on the first part. Spans are then clamped to the first part's text.
- **merge** (:meth:`PassageLinkHooks.on_merge`): the second passage's links
  move to the first, spans shifted; a range from the first to the second
  becomes the first passage alone; a range ending on the second ends on the
  first. A link the first passage already has (same type and target) is
  kept once: the one not rejected, with the union of both spans (no span
  when either had none).
- **delete** (:meth:`PassageLinkHooks.has_links`): refused while the
  passage starts or ends a held link.
- **redact** (:meth:`PassageLinkHooks.on_redact`): wiki "5. Review",
  redaction: a span wholly before the hidden range stays, one wholly after
  moves by the change in length, one that overlaps it is widened or cut to
  cover the placeholder.
- **replace import**: refused with 409 ``transcript_has_links`` while the
  meeting holds a held link (:func:`meeting_has_links`); with ``force`` the
  passages go and their links with them (``CASCADE``).
- **after an import or a review change**: the issue-key rule runs again for
  the meeting once the transaction commits (task ``link_passages``).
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
from specivo.models.provenance import ORIGIN_RULE
from specivo.services import passage_hooks

logger = logging.getLogger(__name__)


def held_clause() -> ColumnElement[bool]:
    """Links that block a delete or a replace: not rejected, and not an unconfirmed rule link."""
    rule = and_(
        PassageLink.origin == ORIGIN_RULE,
        PassageLink.origin_detail == RULE_ISSUE_KEY,
        PassageLink.confirmed_at.is_(None),
    )
    return and_(PassageLink.rejected_at.is_(None), not_(rule))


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
        moves = update(PassageLink).execution_options(synchronize_session=False)
        # A span wholly in the second part goes with it.
        await session.execute(
            moves.where(PassageLink.passage_id == passage_id, PassageLink.span_start >= cut).values(
                passage_id=new_passage_id,
                span_start=func.greatest(PassageLink.span_start - second_offset, 0),
                span_end=PassageLink.span_end - second_offset,
            )
        )
        # A span across the cut covers both parts: a range, so none of its words is lost.
        await session.execute(
            moves.where(
                PassageLink.passage_id == passage_id, PassageLink.span_start < cut, PassageLink.span_end > cut
            ).values(end_passage_id=new_passage_id, span_start=None, span_end=None)
        )
        # A range that ended on the passage ends on its second part now.
        await session.execute(
            moves.where(PassageLink.end_passage_id == passage_id).values(end_passage_id=new_passage_id)
        )
        await session.execute(_clamp_spans(passage_id))
        await session.execute(_clamp_spans(new_passage_id))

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
            if first.rejected_at is not None and second.rejected_at is None:
                keep, drop = second, first
            else:
                keep, drop = first, second
            span = _union([_shifted(first, 0), _shifted(second, shift)])
            await session.delete(drop)
            await session.flush()
            # Moved here already (and rebased), so the caller's move of the second passage's links skips it.
            keep.passage_id = first_id
            keep.span_start, keep.span_end = span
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


def queue_rule_runs(meeting_ids: list[int]) -> int:
    """Queue ``link_passages`` for each meeting; how many went. Never raises (the next change queues it again)."""
    from specivo.tasks.meetings import link_passages

    queued = 0
    for meeting_id in sorted(set(meeting_ids)):
        try:
            link_passages.apply_async(args=[meeting_id], retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything
            logger.warning("Could not queue the passage link rule of meeting %d (%s)", meeting_id, type(exc).__name__)
            continue
        queued += 1
    return queued


def _queue_committed(meeting_ids: list[int]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_rule_runs, meeting_ids)


_pending: AfterCommitQueue[int] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def pending_rule_runs(session: AsyncSession) -> list[int]:
    """The meetings whose rule run the session's transaction queues when it commits (tests)."""
    return _pending.pending(session)


async def _after_change(
    session: AsyncSession, meeting_id: int, _changed: Sequence[int] = (), _removed: Sequence[int] = ()
) -> None:
    _pending.append(session, meeting_id)


_hooks = PassageLinkHooks()


def install() -> None:
    """Register the hooks (idempotent); called on import."""
    from specivo.services import transcript_service

    passage_hooks.register_link_hooks(_hooks)
    passage_hooks.register_reindex(_after_change)
    passage_hooks.register_imported(_after_change)
    transcript_service.register_link_check(meeting_has_links)


install()
