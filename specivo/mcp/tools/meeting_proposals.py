"""MCP tool of the ``meetings`` toolset for proposals (``specivo_meeting_proposals``).

An agent with no model in Specivo extracts a meeting itself: it reads the
transcript (``specivo_read_transcript``), then proposes the summary, decisions,
action items and links in one ``op="propose"`` call, each item citing its
passages. Nothing changes until a person accepts (or, with the project
setting ``ai_agent_confirm``, an agent through a different key).

- ``list``: the meeting's proposals (``view_meetings``);
- ``propose``: a batch; each item is stored or dropped on its own
  (``MeetingProposalService.propose``; ``manage_meetings``);
- ``accept``, ``reject``: one proposal (``meeting_proposal_accept``;
  ``manage_meetings``).

The tool finds the meeting as every meetings route does
(``meeting_common.open_meeting``); the services check the permissions, the
"on behalf of" guard and the meeting's lock. Proposed text is untrusted: the
answers print it inside a content block.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core.exceptions import ValidationError
from specivo.mcp.tools.meeting_common import open_meeting
from specivo.mcp.tools.meeting_passage_links import _tracker_id
from specivo.mcp.tools.meeting_passages import _audit, _check_op, _Target
from specivo.mcp.untrusted import content_block, one_line
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting_proposal import STATUS_PROPOSED, MeetingProposal
from specivo.models.project import Project
from specivo.schemas.meeting_proposal import ProposalOut
from specivo.services import meeting_proposal_accept, meeting_proposal_reads
from specivo.services.entity_link_types import decision_ref
from specivo.services.meeting_proposal_service import STATUS_STORED, ItemOutcome, MeetingProposalService
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User

_proposals = MeetingProposalService()

PROPOSAL_OPS: tuple[str, ...] = ("list", "propose", "accept", "reject")
#: The most proposals a list prints.
LIST_MAX = 100

#: The payload fields in the order a line prints them.
_FIELDS = ("text", "title", "statement", "rationale", "assignee", "due_date", "target", "link_type")


def _passages(numbers: list[int]) -> str:
    return ", ".join(f"p{n}" for n in numbers)


def _who(out: ProposalOut) -> str:
    """``by claude-code (alex) for priya``, ``by build-bot, autonomous``, ``for: unknown``."""
    prov = out.provenance
    agent = prov.agent.client if prov.agent is not None and prov.agent.client else None
    by = " ".join(part for part in (one_line(agent) if agent else None, f"({one_line(prov.by)})" if prov.by else None)
                  if part)  # fmt: skip
    head = f"{prov.origin}" + (f" {one_line(prov.detail)}" if prov.detail else "") + (f" by {by}" if by else "")
    if prov.acting == "autonomous":
        return f"{head}, autonomous"
    if prov.acting == "on_behalf_of":
        return f"{head} for {one_line(prov.on_behalf_of)}"
    return f"{head}, on behalf of: unknown"


def _decided(out: ProposalOut) -> str:
    if out.status == STATUS_PROPOSED:
        return ""
    by = f" by {one_line(out.provenance.decided_by)}" if out.provenance.decided_by else ""
    return f"; {out.status}{by} ({out.provenance.confirmation})"


def _head(out: ProposalOut) -> str:
    """``#12 [proposed] decision (p3, p4) agent by claude-code (alex) for alex``."""
    return f"#{out.id} [{out.status}] {out.kind} ({_passages(out.passage_numbers)}) {_who(out)}{_decided(out)}"


def _text_rows(out: ProposalOut) -> list[str]:
    """The proposed text of *out* (and what was accepted, when edited), one ``| `` line per field."""
    rows: list[str] = []
    for label, payload in (("", out.payload), ("accepted ", out.decided_payload)):
        if payload is None:
            continue
        rows.extend(
            f"| #{out.id} {label}{name}: {one_line(str(payload[name]))}" for name in _FIELDS if payload.get(name)
        )
    if out.quote:
        rows.append(f"| #{out.id} quote: {one_line(out.quote)}")
    return rows


def proposal_lines(outs: list[ProposalOut]) -> list[str]:
    """Each proposal's head line, then all their text in one content block."""
    heads = [_head(out) for out in outs[:LIST_MAX]]
    rows = [row for out in outs[:LIST_MAX] for row in _text_rows(out)]
    more = [f"... and {len(outs) - LIST_MAX} more"] if len(outs) > LIST_MAX else []
    return [*heads, *more, *content_block(rows, "proposed meeting items")]


async def _list(session: AsyncSession, user: User, target: _Target, status: str | None) -> tuple[str, str]:
    rows = await _proposals.for_meeting(session, target.meeting, status)
    outs = await meeting_proposal_reads.proposals_out(session, user, rows)
    if not outs:
        return "listed", f"{target.ref.text} has no proposals" + (f" with status {status}." if status else ".")
    open_count = sum(1 for o in outs if o.status == STATUS_PROPOSED)
    head = f"Proposals of {target.ref.text}: {len(outs)} ({open_count} open)."
    return "listed", "\n".join([head, *proposal_lines(outs)])


def _outcome_line(outcome: ItemOutcome) -> str:
    kind = f" ({outcome.kind})" if outcome.kind else ""
    if outcome.status == STATUS_STORED and outcome.proposal is not None:
        return f"- item {outcome.index}: proposed #{outcome.proposal.id}{kind}"
    return f"- item {outcome.index}: dropped{kind}, {outcome.reason}: {one_line(outcome.message)[:200]}"


async def _propose(session: AsyncSession, user: User, target: _Target, items: list[Any] | None) -> tuple[str, str]:
    if not items:
        raise ValidationError(
            message="op='propose' needs items: [{kind, payload, passage_numbers, quote?}]", field="items"
        )
    outcomes = await _proposals.propose(session, target.meeting, items, user)
    stored = sum(1 for o in outcomes if o.status == STATUS_STORED)
    head = (
        f"Proposed {stored} of {len(outcomes)} items for {target.ref.text}; nothing else was changed. "
        "A person accepts them in Specivo (or an agent with another key, where the project allows it)."
    )
    return f"proposed:{stored}", "\n".join([head, *(_outcome_line(o) for o in outcomes)])


async def _made_text(session: AsyncSession, proposal: MeetingProposal, target: _Target) -> str:
    """What accepting made, as refs: ``decision:ACME/3``, ``action item #7 and ACME-41``, ``link #5``, the summary."""
    parts: list[str] = []
    if proposal.result_decision_id is not None:
        row = (
            await session.execute(
                select(Project.key, Decision.number)
                .join(Project, Project.id == Decision.project_id)
                .where(Decision.id == proposal.result_decision_id)
            )
        ).first()
        if row is not None:
            parts.append(decision_ref(str(row[0]), int(row[1])))
    if proposal.result_action_item_id is not None:
        parts.append(f"action item #{proposal.result_action_item_id}")
    if proposal.result_issue_id is not None:
        issue = await session.get(Issue, proposal.result_issue_id)
        if issue is not None:
            parts.append(f"issue {issue.display_key}")
    if proposal.result_passage_link_id is not None:
        parts.append(f"passage link #{proposal.result_passage_link_id}")
    return " and ".join(parts) or f"the summary of {target.ref.text}"


async def _accept(
    session: AsyncSession,
    user: User,
    target: _Target,
    proposal_id: int,
    edits: dict[str, Any] | None,
    tracker: str | None,
) -> tuple[str, str]:
    tracker_id = await _tracker_id(session, tracker) if tracker else None
    options = meeting_proposal_accept.AcceptOptions(edits=edits, issue_tracker_id=tracker_id)
    proposal = await meeting_proposal_accept.accept(session, target.meeting, proposal_id, user, options)
    made = await _made_text(session, proposal, target)
    state = meeting_proposal_reads.confirmation_of(proposal)
    edited = " with your edits" if proposal.decided_payload is not None else ""
    return "accepted", f"Accepted #{proposal.id} ({proposal.kind}){edited}: created {made} ({state})."


async def _reject(session: AsyncSession, user: User, target: _Target, proposal_id: int) -> tuple[str, str]:
    proposal = await meeting_proposal_accept.reject(session, target.meeting, proposal_id, user)
    return "rejected", f"Rejected #{proposal.id} ({proposal.kind}); it stays in the list as rejected."


def _proposal_id(op: str, proposal_id: int | None) -> int:
    if proposal_id is None:
        raise ValidationError(message=f"op='{op}' needs proposal_id", field="proposal_id")
    return proposal_id


async def meeting_proposals(
    session: AsyncSession,
    user: User,
    ref: str,
    op: str,
    *,
    items: list[Any] | None = None,
    proposal_id: int | None = None,
    edits: dict[str, Any] | None = None,
    create_issue_tracker: str | None = None,
    status: str | None = None,
) -> str:
    """Run *op* on the proposals of meeting *ref*; see ``specivo_meeting_proposals``."""
    _check_op(op, PROPOSAL_OPS)
    permission = Permission.VIEW_MEETINGS if op == "list" else Permission.MANAGE_MEETINGS
    parsed, project, meeting = await open_meeting(session, user, ref, permission)
    target = _Target(parsed, project.id, meeting, 0)
    if op == "list":
        outcome, answer = await _list(session, user, target, status)
    elif op == "propose":
        outcome, answer = await _propose(session, user, target, items)
    elif op == "accept":
        outcome, answer = await _accept(
            session, user, target, _proposal_id(op, proposal_id), edits, create_issue_tracker
        )
    else:
        outcome, answer = await _reject(session, user, target, _proposal_id(op, proposal_id))
    outcome, _sep, count = outcome.partition(":")
    extra: dict[str, Any] = {"outcome": outcome}
    if count:
        extra["proposed"] = int(count)
        extra["items"] = len(items or [])
    if proposal_id is not None and op in ("accept", "reject"):
        extra["proposal_id"] = proposal_id
    await _audit(session, user, "meeting_proposals", target, op, **extra)
    return answer


async def show_part(session: AsyncSession, meeting: Meeting, reader: User) -> list[str]:
    """The ``proposals`` part of ``specivo_show_meeting``: the open ones in full, a count of the decided ones."""
    rows = await _proposals.for_meeting(session, meeting)
    outs = await meeting_proposal_reads.proposals_out(session, reader, rows)
    if not outs:
        return ["Proposals: none"]
    open_ones = [o for o in outs if o.status == STATUS_PROPOSED]
    head = f"Proposals: {len(open_ones)} open, {len(outs) - len(open_ones)} decided"
    return [head, *(proposal_lines(open_ones) if open_ones else [])]
