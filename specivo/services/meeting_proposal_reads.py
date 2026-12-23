"""Reading meeting proposals: the shape a reader of the meeting sees.

The caller found the meeting for the reader (``meeting_lookup.find_meeting``),
so the reader may open it: a meeting they may not open has no proposals for
them (404 before this runs). Here:

- a **link** proposal whose target the reader (or the person an agent acts
  for) cannot see is left out: its payload names the target;
- **people** (who proposed, for whom, who decided) are named only when every
  viewer may list them (``link_provenance``: ``a person`` otherwise); an API
  key's label only to its owner or an administrator;
- the **result** is the ids of what accepting made, never their text.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from specivo.models.meeting_proposal import KIND_LINK, STATUS_ACCEPTED, STATUS_PROPOSED, STATUS_REJECTED
from specivo.schemas.meeting_proposal import ProposalOut, ProposalProvenanceOut, ProposalResultOut
from specivo.services import link_provenance, provenance
from specivo.services.meeting_proposal_service import target_visible

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting_proposal import MeetingProposal
    from specivo.models.user import User


def _as_provenance_row(proposal: MeetingProposal) -> SimpleNamespace:
    """The proposal in the column names of ``ProvenanceMixin``, so ``link_provenance`` names its people."""
    accepted = proposal.status == STATUS_ACCEPTED
    rejected = proposal.status == STATUS_REJECTED
    return SimpleNamespace(
        origin=proposal.origin,
        origin_detail=proposal.origin_detail,
        created_by_id=proposal.proposed_by_id,
        created_via_api_key_id=proposal.proposed_via_api_key_id,
        created_agent_session_id=proposal.proposed_agent_session_id,
        created_on_behalf_of_id=proposal.proposed_on_behalf_of_id,
        created_autonomous=proposal.proposed_autonomous,
        confirmed_by_id=proposal.decided_by_id if accepted else None,
        confirmed_via_api_key_id=proposal.decided_via_api_key_id if accepted else None,
        confirmed_on_behalf_of_id=proposal.decided_on_behalf_of_id if accepted else None,
        confirmed_at=proposal.decided_at if accepted else None,
        confirmed_channel_unknown=proposal.decided_channel_unknown if accepted else False,
        rejected_at=proposal.decided_at if rejected else None,
        rejected_by_id=proposal.decided_by_id if rejected else None,
        rejected_on_behalf_of_id=proposal.decided_on_behalf_of_id if rejected else None,
    )


def confirmation_of(proposal: MeetingProposal) -> str:
    """``unconfirmed`` while open, ``rejected``, else how it was accepted (``confirmed``, ``agent_confirmed``...)."""
    if proposal.status == STATUS_PROPOSED:
        return provenance.CONFIRMATION_UNCONFIRMED
    if proposal.status == STATUS_REJECTED:
        return provenance.CONFIRMATION_REJECTED
    if proposal.decided_via_api_key_id is not None:
        return provenance.CONFIRMATION_AGENT_CONFIRMED
    if proposal.decided_channel_unknown:
        return provenance.CONFIRMATION_CHANNEL_UNKNOWN
    return provenance.CONFIRMATION_CONFIRMED


def _provenance_out(proposal: MeetingProposal, shape: dict[str, Any]) -> ProposalProvenanceOut:
    acting = provenance.acting(proposal.origin, proposal.proposed_on_behalf_of_id, proposal.proposed_autonomous)
    decided_by = shape.get("confirmed_by") or shape.get("rejected_by")
    decided_for = shape.get("confirmed_on_behalf_of") or shape.get("rejected_on_behalf_of")
    return ProposalProvenanceOut(
        origin=proposal.origin,
        detail=proposal.origin_detail,
        by=shape.get("by"),
        agent=shape.get("agent"),
        acting=acting,
        on_behalf_of=shape.get("on_behalf_of"),
        confirmation=confirmation_of(proposal),
        decided_by=decided_by,
        decided_on_behalf_of=decided_for,
    )


def _result_out(proposal: MeetingProposal) -> ProposalResultOut | None:
    if proposal.status != STATUS_ACCEPTED:
        return None
    return ProposalResultOut(
        decision_id=proposal.result_decision_id,
        issue_id=proposal.result_issue_id,
        action_item_id=proposal.result_action_item_id,
        passage_link_id=proposal.result_passage_link_id,
    )


async def readable(session: AsyncSession, reader: User, proposals: Sequence[MeetingProposal]) -> list[MeetingProposal]:
    """*proposals* without the link proposals whose target *reader* (and an agent's person) may not see."""
    targets = {str(p.payload.get("target", "")) for p in proposals if p.kind == KIND_LINK}
    seen = {target: await target_visible(session, reader, target) for target in sorted(targets)}
    return [p for p in proposals if p.kind != KIND_LINK or seen.get(str(p.payload.get("target", "")), False)]


async def proposals_out(session: AsyncSession, reader: User, proposals: Sequence[MeetingProposal]) -> list[ProposalOut]:
    """The read shape of *proposals* (of a meeting *reader* may open) for *reader*, in their order."""
    shown = await readable(session, reader, proposals)
    if not shown:
        return []
    shapes = await link_provenance.shapes_for(session, reader, [_as_provenance_row(p) for p in shown])
    return [
        ProposalOut(
            id=p.id,
            kind=p.kind,
            status=p.status,
            payload=dict(p.payload),
            decided_payload=dict(p.decided_payload) if p.decided_payload is not None else None,
            passage_numbers=list(p.passage_numbers),
            quote=p.quote,
            provenance=_provenance_out(p, shape),
            result=_result_out(p),
            created_at=p.created_at,
            decided_at=p.decided_at,
        )
        for p, shape in zip(shown, shapes, strict=True)
    ]
