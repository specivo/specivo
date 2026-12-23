"""Meeting proposals API: what an agent or the project's model proposes for a meeting, and its review.

Under ``/projects/{key}/meetings/{n}/proposals/`` (a meeting is found as on
every meetings route, ``meeting_lookup.find_meeting``: 404 for a meeting the
caller may not open, for an agent also one its person may not open):

- ``GET``: the meeting's proposals (``?status=proposed|accepted|rejected``),
  oldest first; ``view_meetings``.
- ``POST``: a batch ``{items: [...]}``; answers per item, ``proposed`` with
  its id or ``dropped`` with the reason (200 even when every item was
  dropped). Through an API key only (403 ``proposal_needs_agent`` in a
  browser session); ``manage_meetings`` (403).
- ``POST {id}/accept/`` (``edits``, ``create_issue``) and ``POST {id}/reject/``:
  ``manage_meetings``; through a key only with the project setting
  ``ai_agent_confirm``, and an accept never through the proposing key
  (403 ``agent_accept_not_allowed``); 409 ``already_decided``.

See ``specivo.services.meeting_proposal_service`` and ``meeting_proposal_accept``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting_proposal import MeetingProposal
from specivo.models.user import User
from specivo.schemas.meeting_proposal import (
    ProposalAcceptIn,
    ProposalBatchIn,
    ProposalBatchOut,
    ProposalItemOutcomeOut,
    ProposalOut,
)
from specivo.services import meeting_proposal_accept, meeting_proposal_reads
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_proposal_service import STATUS_STORED, MeetingProposalService, proposal_not_found
from specivo.services.permission_service import Permission

router = APIRouter(tags=["meetings"])
_proposals = MeetingProposalService()

_BASE = "/projects/{project_key}/meetings/{number}/proposals"
Status = Literal["proposed", "accepted", "rejected"]


async def _one_out(db: AsyncSession, proposal: MeetingProposal, reader: User) -> ProposalOut:
    out = await meeting_proposal_reads.proposals_out(db, reader, [proposal])
    if not out:  # pragma: no cover - deciding a link proposal needs sight of its target
        raise proposal_not_found()
    return out[0]


@router.get(f"{_BASE}/", response_model=list[ProposalOut])
async def list_proposals(
    project_key: str,
    number: int,
    request: Request,
    status: Status | None = Query(None, description="Only proposals with this status"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[ProposalOut]:
    """The meeting's proposals, oldest first; a link proposal to an item you may not see is left out."""
    _project, meeting = await find_meeting(db, project_key, number, current_user, request=request)
    rows = await _proposals.for_meeting(db, meeting, status)
    return await meeting_proposal_reads.proposals_out(db, current_user, rows)


@router.post(f"{_BASE}/", response_model=ProposalBatchOut)
async def propose(
    project_key: str,
    number: int,
    data: ProposalBatchIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ProposalBatchOut:
    """Propose a batch of items; each is stored or dropped on its own, and nothing else changes."""
    _project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request=request
    )
    outcomes = await _proposals.propose(db, meeting, data.items, current_user)
    items = [
        ProposalItemOutcomeOut(
            index=o.index,
            status=o.status,
            kind=o.kind,
            id=o.proposal.id if o.proposal is not None else None,
            reason=o.reason,
            message=o.message,
        )
        for o in outcomes
    ]
    stored = sum(1 for o in outcomes if o.status == STATUS_STORED)
    return ProposalBatchOut(proposed=stored, dropped=len(outcomes) - stored, items=items)


@router.post(f"{_BASE}/{{proposal_id}}/accept/", response_model=ProposalOut)
async def accept_proposal(
    project_key: str,
    number: int,
    proposal_id: int,
    request: Request,
    data: ProposalAcceptIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ProposalOut:
    """Accept a proposal: the decision, action item, link or summary is created; 409 when already decided."""
    _project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request=request
    )
    body = data or ProposalAcceptIn()
    options = meeting_proposal_accept.AcceptOptions(
        edits=body.edits, issue_tracker_id=body.create_issue.tracker_id if body.create_issue else None
    )
    proposal = await meeting_proposal_accept.accept(db, meeting, proposal_id, current_user, options)
    return await _one_out(db, proposal, current_user)


@router.post(f"{_BASE}/{{proposal_id}}/reject/", response_model=ProposalOut)
async def reject_proposal(
    project_key: str,
    number: int,
    proposal_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ProposalOut:
    """Reject a proposal: it stays, with status ``rejected``; 409 when already decided."""
    _project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request=request
    )
    proposal = await meeting_proposal_accept.reject(db, meeting, proposal_id, current_user)
    return await _one_out(db, proposal, current_user)
