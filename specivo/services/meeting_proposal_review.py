"""Reviewing a meeting's proposals on its page: the proposals grouped for the reader, and "Accept all" of a kind.

The caller found the meeting for the reader (``meeting_lookup.find_meeting``);
the reads go through ``meeting_proposal_reads`` (a link proposal naming a
target the reader may not see is left out, people the reader may not list are
"a person", a redacted passage hides the words).

:func:`review_for`
    The open proposals by kind (summary, decisions, action items, links), the
    rejected ones, and for the accepted ones the proposal behind each object
    accepting made (a decision, an action item) and the latest accepted
    summary, so the outcomes lists can say who proposed and who accepted them.
    Only for a reader with ``manage_meetings``: readers without it see the
    accepted outcomes and no proposals.

:func:`accept_all`
    Accepts the open proposals of one kind (decisions, action items or links;
    a summary is one text, so there is no "all" of it) that the reader was
    shown: the page sends the ids of every open one it lists, and a proposal that arrived after the page
    was drawn is left open and counted (``newer``), so an agent cannot slip one
    into a bulk accept. Each is accepted in its own savepoint through
    ``meeting_proposal_accept.accept``, so each one is checked as a single
    accept is. A proposal the transcript has since outrun
    (``numbers_unknown``) is skipped; one that is refused (a redacted passage,
    a target gone, a permission) is reported with its message and the others
    go on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting_proposal import (
    KIND_ACTION_ITEM,
    KIND_DECISION,
    KIND_LINK,
    KIND_SUMMARY,
    KINDS,
    STATUS_ACCEPTED,
    STATUS_PROPOSED,
    STATUS_REJECTED,
)
from specivo.services import meeting_proposal_accept, meeting_proposal_reads
from specivo.services.meeting_proposal_service import MeetingProposalService

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User
    from specivo.schemas.meeting_proposal import ProposalOut

#: The kinds "Accept all" takes; a summary is one text, accepted one at a time.
BULK_KINDS: tuple[str, ...] = (KIND_DECISION, KIND_ACTION_ITEM, KIND_LINK)

_proposals = MeetingProposalService()


@dataclass(frozen=True, slots=True)
class ProposalGroup:
    """The open proposals of one kind, oldest first, and how many of them can be accepted as they are."""

    kind: str
    items: list[ProposalOut]

    @property
    def acceptable(self) -> int:
        return sum(1 for p in self.items if can_accept(p))


@dataclass(slots=True)
class ProposalReview:
    """What the Summary and outcomes tab shows of a meeting's proposals; see :func:`review_for`."""

    groups: list[ProposalGroup] = field(default_factory=list)
    rejected: list[ProposalOut] = field(default_factory=list)
    #: The accepted proposal behind a decision, by the decision's id.
    by_decision: dict[int, ProposalOut] = field(default_factory=dict)
    #: The accepted proposal behind an action item, by the item's id.
    by_action_item: dict[int, ProposalOut] = field(default_factory=dict)
    #: The summary accepted last, when the meeting's summary came from a proposal.
    summary: ProposalOut | None = None

    @property
    def open_count(self) -> int:
        return sum(len(group.items) for group in self.groups)


def can_accept(proposal: ProposalOut) -> bool:
    """Whether an open proposal can be accepted at all: its passages still say what was proposed."""
    return proposal.status == STATUS_PROPOSED and not proposal.numbers_unknown and not proposal.redacted


def _accepted_summary(accepted: list[ProposalOut], meeting: Meeting) -> ProposalOut | None:
    """The summary proposal accepted last, when the meeting's summary is still the one it wrote."""
    if meeting.summary_origin is None or not meeting.summary:
        return None
    summaries = [p for p in accepted if p.kind == KIND_SUMMARY and p.decided_at is not None]
    if not summaries:
        return None
    latest = max(summaries, key=lambda p: (p.decided_at, p.id))
    # A summary rewritten by hand since is the writer's own: the label would name the wrong author.
    text = (latest.decided_payload or latest.payload).get("text")
    return latest if text == meeting.summary else None


async def review_for(session: AsyncSession, meeting: Meeting, reader: User, *, manage: bool = True) -> ProposalReview:
    """The proposals of *meeting* as *reader* reviews them; without *manage*, only the accepted ones (the labels)."""
    rows = await _proposals.for_meeting(session, meeting, None if manage else STATUS_ACCEPTED)
    shown = await meeting_proposal_reads.proposals_out(session, reader, rows)
    review = ProposalReview()
    open_by_kind: dict[str, list[ProposalOut]] = {kind: [] for kind in KINDS}
    accepted: list[ProposalOut] = []
    for proposal in shown:
        if proposal.status == STATUS_PROPOSED:
            open_by_kind[proposal.kind].append(proposal)
        elif proposal.status == STATUS_REJECTED:
            review.rejected.append(proposal)
        elif proposal.status == STATUS_ACCEPTED:
            accepted.append(proposal)
            result = proposal.result
            if result is not None and result.decision_id is not None:
                review.by_decision[result.decision_id] = proposal
            if result is not None and result.action_item_id is not None:
                review.by_action_item[result.action_item_id] = proposal
    review.groups = [ProposalGroup(kind, items) for kind, items in open_by_kind.items() if items]
    # The latest decision first: the toggle reads as a log of what was turned down.
    review.rejected.sort(key=lambda p: (p.decided_at is not None, p.decided_at, p.id), reverse=True)
    review.summary = _accepted_summary(accepted, meeting)
    return review


async def open_count(session: AsyncSession, meeting: Meeting, reader: User) -> int:
    """How many open proposals of *meeting* *reader* sees (the tab's badge)."""
    rows = await _proposals.for_meeting(session, meeting, STATUS_PROPOSED)
    return len(await meeting_proposal_reads.readable(session, reader, rows))


@dataclass(slots=True)
class BulkOutcome:
    """What "Accept all" did: how many it accepted, skipped (stale) or left as new, and each refusal by proposal id."""

    accepted: int = 0
    skipped: int = 0
    #: Open proposals of the kind the reader was not shown (proposed after the page was drawn): left open.
    newer: int = 0
    refused: dict[int, str] = field(default_factory=dict)


async def accept_all(
    session: AsyncSession, meeting: Meeting, kind: str, actor: User, shown: Collection[int]
) -> BulkOutcome:
    """Accept the open proposals of *kind* on *meeting* among *shown* (the ids the page listed); see above."""
    if kind not in BULK_KINDS:
        raise ValidationError(_("Only decisions, action items and links can be accepted all at once"), field="kind")
    wanted = set(shown)
    rows = await _proposals.for_meeting(session, meeting, STATUS_PROPOSED)
    outcome = BulkOutcome()
    for proposal in await meeting_proposal_reads.readable(session, actor, [p for p in rows if p.kind == kind]):
        if proposal.numbers_unknown:
            outcome.skipped += 1
            continue
        if proposal.id not in wanted:
            outcome.newer += 1
            continue
        proposal_id = proposal.id
        try:
            async with session.begin_nested():
                await meeting_proposal_accept.accept(session, meeting, proposal_id, actor)
        except AppError as exc:
            outcome.refused[proposal_id] = exc.message
            continue
        outcome.accepted += 1
    return outcome
