"""Accepting and rejecting a meeting proposal (see ``meeting_proposal_service`` for the whole picture).

**Who may decide.** The route found the meeting with ``manage_meetings``.
A person signed in may accept and reject. Through an API key, or a login
token (which anything holding it can send), a decision needs the project
setting ``ai_agent_confirm``; an accept is never allowed through the key that
proposed it (403 ``agent_accept_not_allowed`` for both). A decided proposal
answers 409 ``already_decided``. The "on behalf of" guard
(``acting_principal.require`` through ``meeting_access.guard``) and the
meeting's row lock with the visibility check again come first; the proposal
is read again under that lock.

**Accepting** creates the real object through its own service, as the
accepter, so that service's own checks apply (``manage_decisions`` for a
decision, ``edit_issues`` or ``manage_wiki`` on a link's target and 404 for a
target the accepter cannot see, ``add_issues`` for an action item's issue):

- ``summary``: ``meetings.summary`` and its provenance columns;
- ``decision``: a decision of the meeting's project whose source is an
  excerpt of the cited passages (its first part starts at the first cited
  passage in reading order), ``PassageLinkService.mark_decision``;
- ``action_item``: an action item from those passages
  (``MeetingActionItemService.create``), with an issue when the accepter
  asks for one (``create_issue``);
- ``link``: a passage link of those passages to the target
  (``PassageLinkService.link``).

The object's provenance is the proposal's (origin ``agent`` or ``llm``, the
proposer, its key and agent session, the person it acted for or
autonomous), and the accepter is its confirmer (``provenance.confirmation_stamp``:
``confirmed`` for a person in a browser, ``agent_confirmed`` through a key,
``confirmed_channel_unknown`` through a login token). ``edits`` are laid over
the payload and checked like it; the proposal keeps the payload as proposed
and stores what was accepted in ``decided_payload``.

**Rejecting** keeps the row with status ``rejected`` and who rejected it.

Each decision is audited (``meeting_proposal_decided``: the proposal's id,
kind and decision, whether it was edited, what it made; never its text).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pydantic

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting_proposal import (
    KIND_ACTION_ITEM,
    KIND_DECISION,
    KIND_LINK,
    KIND_SUMMARY,
    STATUS_ACCEPTED,
    STATUS_PROPOSED,
    STATUS_REJECTED,
    MeetingProposal,
)
from specivo.models.project import Project
from specivo.schemas.decision import PassageDecisionCreate
from specivo.schemas.meeting_action_item import ActionItemCreate, ActionItemIssueCreate
from specivo.schemas.passage_link import PassageLinkCreate
from specivo.services import acting_principal, domain_events, meeting_participants, meeting_proposal_redaction
from specivo.services import meeting_proposal_payloads as payloads
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_action_item_service import MeetingActionItemService
from specivo.services.meeting_proposal_service import get_proposal, proposal_not_found, target_visible
from specivo.services.meeting_service import principal_details
from specivo.services.meeting_visibility import reader_ids
from specivo.services.passage_link_service import PassageLinkService
from specivo.services.permission_service import Permission
from specivo.services.provenance import ConfirmationStamp, agent_confirm_allowed, confirmation_stamp
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.user import User

CODE_AGENT_ACCEPT_NOT_ALLOWED = "agent_accept_not_allowed"
CODE_ALREADY_DECIDED = "already_decided"
#: The cited numbers no longer name the words proposed (an import, a deleted passage): propose again.
CODE_STALE = "proposal_stale"
#: A cited passage was redacted since: what was proposed may hold the hidden words.
CODE_REDACTED = "proposal_redacted"

_links = PassageLinkService()
_items = MeetingActionItemService()
_audit = SecurityAuditService()


@dataclass(frozen=True, slots=True)
class AcceptOptions:
    """What an accept may add: ``edits`` to the payload, and for an action item an issue of ``tracker_id``."""

    edits: Mapping[str, Any] | None = None
    issue_tracker_id: int | None = None


@dataclass(slots=True)
class _Made:
    """What an accept created, by result column."""

    decision_id: int | None = None
    issue_id: int | None = None
    action_item_id: int | None = None
    passage_link_id: int | None = None


def _refused(message: str) -> AppError:
    return AppError(code=CODE_AGENT_ACCEPT_NOT_ALLOWED, message=message, status_code=403)


async def _require_may_decide(
    session: AsyncSession, meeting: Meeting, proposal: MeetingProposal, actor: User, *, accepting: bool
) -> None:
    """A decision through a key or login token needs ``ai_agent_confirm``; an accept never by the proposing key."""
    if not acting_principal.through_key_or_token(actor.id):
        return
    project = await session.get(Project, meeting.project_id)
    if project is None or not agent_confirm_allowed(project.settings):
        raise _refused(_("This project does not let agents accept or reject proposals; a person does it"))
    principal = acting_principal.principal_for(actor.id)
    key_id = principal.api_key_id if principal is not None else None
    same_key = key_id is not None and key_id == proposal.proposed_via_api_key_id
    if accepting and (same_key or actor.id == proposal.proposed_by_id):
        # Another key or a login token of the proposing account is the same agent.
        raise _refused(_("A proposal cannot be accepted through the API key that proposed it"))


async def _require_current(session: AsyncSession, meeting: Meeting, proposal: MeetingProposal) -> None:
    """An accept needs the cited passages as proposed: 409 when they were renumbered or redacted since."""
    if proposal.numbers_unknown:
        raise AppError(
            code=CODE_STALE,
            message=_("The transcript changed since this was proposed; propose it again"),
            status_code=409,
        )
    if await meeting_proposal_redaction.masked_ids(session, meeting.conversation_id, [proposal]):
        raise AppError(
            code=CODE_REDACTED,
            message=_("A cited passage was redacted since this was proposed; reject it"),
            status_code=409,
        )


def _already_decided_message(status: str) -> str:
    """One whole sentence per status, so no stored status value lands inside a translated sentence."""
    if status == STATUS_ACCEPTED:
        return _("This proposal was already accepted.")
    if status == STATUS_REJECTED:
        return _("This proposal was already rejected.")
    return _("This proposal was already decided.")


def _require_open(proposal: MeetingProposal) -> None:
    if proposal.status != STATUS_PROPOSED:
        raise AppError(
            code=CODE_ALREADY_DECIDED,
            message=_already_decided_message(proposal.status),
            status_code=409,
        )


def _proposer_provenance(proposal: MeetingProposal) -> dict[str, Any]:
    """The ``created_*`` provenance of an object made from *proposal*: the proposer's, not the accepter's."""
    return {
        "origin": proposal.origin,
        "origin_detail": proposal.origin_detail,
        "created_by_id": proposal.proposed_by_id,
        "created_via_api_key_id": proposal.proposed_via_api_key_id,
        "created_agent_session_id": proposal.proposed_agent_session_id,
        "created_on_behalf_of_id": proposal.proposed_on_behalf_of_id,
        "created_autonomous": proposal.proposed_autonomous,
    }


def _restamp(row: Any, proposal: MeetingProposal, confirmed: ConfirmationStamp) -> None:
    for name, value in {**_proposer_provenance(proposal), **confirmed.columns()}.items():
        setattr(row, name, value)


def _parts(proposal: MeetingProposal) -> list[dict[str, int]]:
    return [{"from": number} for number in proposal.passage_numbers]


def _invalid(exc: Exception, field: str = "edits") -> ValidationError:
    return ValidationError(str(exc), field=field)


def _validated[M: pydantic.BaseModel](model: type[M], data: dict[str, Any]) -> M:
    """*data* as *model* (the service's own request schema), or 422 naming the first bad field."""
    try:
        return model.model_validate(data)
    except pydantic.ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "edits"
        raise ValidationError(f"{field}: {first.get('msg', 'invalid value')}", field=field) from None


async def _assignee_id(session: AsyncSession, actor: User, login: str | None) -> int | None:
    if not login:
        return None
    try:
        return (await meeting_participants.user_ids_by_login(session, actor, [login]))[0]
    except ValidationError:
        raise ValidationError(_("The assignee is not a user you may name"), field="assignee") from None


Handler = Callable[
    ["AsyncSession", "Meeting", MeetingProposal, dict[str, Any], "User", AcceptOptions, ConfirmationStamp],
    Awaitable[_Made],
]


async def _accept_summary(
    session: AsyncSession,
    meeting: Meeting,
    proposal: MeetingProposal,
    payload: dict[str, Any],
    actor: User,
    _options: AcceptOptions,
    _confirmed: ConfirmationStamp,
) -> _Made:
    readers_before = await reader_ids(session, meeting)
    meeting.summary = payload["text"]
    meeting.summary_origin = proposal.origin
    meeting.summary_by_id = proposal.proposed_by_id
    meeting.summary_on_behalf_of_id = proposal.proposed_on_behalf_of_id
    meeting.summary_confirmed_by_id = actor.id
    await session.flush()
    await session.refresh(meeting)
    await domain_events.meeting_updated(session, meeting, actor, ["summary"], readers_before)
    return _Made()


async def _accept_decision(
    session: AsyncSession,
    meeting: Meeting,
    proposal: MeetingProposal,
    payload: dict[str, Any],
    actor: User,
    _options: AcceptOptions,
    confirmed: ConfirmationStamp,
) -> _Made:
    data = _validated(
        PassageDecisionCreate,
        {
            "title": payload["title"],
            "statement": payload["statement"],
            "rationale": payload.get("rationale"),
            "parts": _parts(proposal),
        },
    )
    decision = await _links.mark_decision(session, meeting, data, actor)
    _restamp(decision, proposal, confirmed)
    await session.flush()
    return _Made(decision_id=decision.id)


async def _accept_action_item(
    session: AsyncSession,
    meeting: Meeting,
    proposal: MeetingProposal,
    payload: dict[str, Any],
    actor: User,
    options: AcceptOptions,
    confirmed: ConfirmationStamp,
) -> _Made:
    data = _validated(
        ActionItemCreate,
        {
            "text": payload["text"],
            "assignee_id": await _assignee_id(session, actor, payload.get("assignee")),
            "due_date": payload.get("due_date"),
            "parts": _parts(proposal),
        },
    )
    item = await _items.create(session, meeting, data, actor)
    _restamp(item, proposal, confirmed)
    await session.flush()
    made = _Made(action_item_id=item.id)
    if options.issue_tracker_id is not None:
        issue, item = await _items.create_issue(
            session, meeting, item.id, ActionItemIssueCreate(tracker_id=options.issue_tracker_id), actor
        )
        made.issue_id = issue.id
    return made


async def _accept_link(
    session: AsyncSession,
    meeting: Meeting,
    proposal: MeetingProposal,
    payload: dict[str, Any],
    actor: User,
    _options: AcceptOptions,
    confirmed: ConfirmationStamp,
) -> _Made:
    data = _validated(
        PassageLinkCreate,
        {"target": payload["target"], "link_type": payload.get("link_type", "discussed"), "parts": _parts(proposal)},
    )
    link = await _links.link(session, meeting, data, actor)
    _restamp(link, proposal, confirmed)
    await session.flush()
    return _Made(passage_link_id=link.id)


_HANDLERS: dict[str, Handler] = {
    KIND_SUMMARY: _accept_summary,
    KIND_DECISION: _accept_decision,
    KIND_ACTION_ITEM: _accept_action_item,
    KIND_LINK: _accept_link,
}


def _record_decision(proposal: MeetingProposal, actor: User, status: str, confirmed: ConfirmationStamp) -> None:
    proposal.status = status
    proposal.decided_by_id = actor.id
    proposal.decided_via_api_key_id = confirmed.confirmed_via_api_key_id
    proposal.decided_on_behalf_of_id = confirmed.confirmed_on_behalf_of_id
    proposal.decided_at = confirmed.confirmed_at
    proposal.decided_channel_unknown = confirmed.confirmed_channel_unknown


async def _targets_visible(session: AsyncSession, actor: User, proposal: MeetingProposal) -> bool:
    """Whether *actor* (and an agent's person) may see every target the link proposal names, edited ones too."""
    if proposal.kind != KIND_LINK:
        return True
    payloads_named = [proposal.payload, *([proposal.decided_payload] if proposal.decided_payload else [])]
    for named in payloads_named:
        if not await target_visible(session, actor, str(named.get("target", ""))):
            return False
    return True


async def _begin(
    session: AsyncSession, meeting: Meeting, proposal_id: int, actor: User, *, accepting: bool
) -> MeetingProposal:
    """The guard, the meeting's lock with the visibility check, the proposal read under it, who may decide."""
    await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
    await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
    proposal = await get_proposal(session, meeting, proposal_id)
    if not await _targets_visible(session, actor, proposal):
        # A link proposal names its target: to someone who may not see it, it does not exist.
        raise proposal_not_found()
    await _require_may_decide(session, meeting, proposal, actor, accepting=accepting)
    _require_open(proposal)
    return proposal


async def accept(
    session: AsyncSession, meeting: Meeting, proposal_id: int, actor: User, options: AcceptOptions | None = None
) -> MeetingProposal:
    """Accept proposal *proposal_id* of *meeting*: create its object; see the module docstring."""
    options = options or AcceptOptions()
    proposal = await _begin(session, meeting, proposal_id, actor, accepting=True)
    await _require_current(session, meeting, proposal)
    if options.issue_tracker_id is not None and proposal.kind != KIND_ACTION_ITEM:
        raise ValidationError(_("Only an action item can be accepted with an issue"), field="create_issue")
    try:
        payload = payloads.merged_payload(proposal.kind, proposal.payload, options.edits)
    except payloads.PayloadError as exc:
        raise _invalid(exc) from None
    if proposal.kind == KIND_LINK and not await target_visible(session, actor, str(payload["target"])):
        # An edited target is checked like a proposed one: every viewer must see it (and it must exist).
        raise ValidationError(_("The link target was not found"), field="edits.target")
    confirmed = confirmation_stamp(actor)
    made = await _HANDLERS[proposal.kind](session, meeting, proposal, payload, actor, options, confirmed)
    edited = payload != proposal.payload
    proposal.decided_payload = payload if edited else None
    proposal.result_decision_id = made.decision_id
    proposal.result_issue_id = made.issue_id
    proposal.result_action_item_id = made.action_item_id
    proposal.result_passage_link_id = made.passage_link_id
    _record_decision(proposal, actor, STATUS_ACCEPTED, confirmed)
    await session.flush()
    await _log(session, meeting, proposal, actor, edited=edited)
    return proposal


async def reject(session: AsyncSession, meeting: Meeting, proposal_id: int, actor: User) -> MeetingProposal:
    """Reject proposal *proposal_id* of *meeting*: the row stays, with status ``rejected``."""
    proposal = await _begin(session, meeting, proposal_id, actor, accepting=False)
    _record_decision(proposal, actor, STATUS_REJECTED, confirmation_stamp(actor))
    await session.flush()
    await _log(session, meeting, proposal, actor, edited=False)
    return proposal


async def _log(
    session: AsyncSession, meeting: Meeting, proposal: MeetingProposal, actor: User, *, edited: bool
) -> None:
    details: dict[str, Any] = {
        "number": meeting.number,
        "proposal_id": proposal.id,
        "kind": proposal.kind,
        "decision": proposal.status,
        "origin": proposal.origin,
    }
    if proposal.status == STATUS_ACCEPTED:
        details["edited"] = edited
        results = {
            "decision_id": proposal.result_decision_id,
            "issue_id": proposal.result_issue_id,
            "action_item_id": proposal.result_action_item_id,
            "passage_link_id": proposal.result_passage_link_id,
        }
        details.update({name: value for name, value in results.items() if value is not None})
    if proposal.decided_via_api_key_id is not None:
        details["api_key_id"] = proposal.decided_via_api_key_id
    details.update(principal_details(actor))
    await _audit.log_event(
        session,
        AuditEvent.MEETING_PROPOSAL_DECIDED,
        user_id=actor.id,
        resource_type="meeting_proposal",
        resource_id=proposal.id,
        project_id=meeting.project_id,
        details=details,
    )
