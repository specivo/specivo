"""How the Summary and outcomes tab shows a meeting's proposals, and how it reads the "Edit and accept" form.

Formatting and form reading only; the reads and the writes are services
(``meeting_proposal_review``, ``meeting_proposal_accept``):

- :func:`proposer_label` / :func:`proposal_label`: who proposed an item and
  who decided it, in words ("Proposed by claude-code on behalf of alex",
  "Proposed by the project's model (automatic)", "..., accepted by priya").
  The people are the logins the read shape names, "a person" for one the
  reader may not list.
- :func:`accept_options`: the form of one proposal turned into the edits an
  accept lays over its payload (only the fields that changed) and, for an
  action item, the issue to create. A required field left empty is refused
  here, with the field named, before anything is written.
- :func:`summary_panel_context`: everything the tab's panel needs, shared by
  the meeting page and the htmx partials that redraw the panel.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from specivo.core.i18n import gettext as _
from specivo.models.meeting_proposal import KIND_ACTION_ITEM, KIND_DECISION, KIND_LINK, KIND_SUMMARY
from specivo.services import link_provenance
from specivo.services import provenance as prov
from specivo.services.meeting_proposal_accept import AcceptOptions
from specivo.services.meeting_proposal_payloads import LINK_TYPES
from specivo.services.meeting_proposal_review import BULK_KINDS, can_accept, review_for
from specivo.web.meeting_selection import markers_context, selection_context
from specivo.web.meeting_view import MEETINGS_GUIDE_URL, plays

if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting import MeetingOut
    from specivo.schemas.meeting_proposal import ProposalOut, ProposalProvenanceOut

#: The guide's section on reviewing proposals (the MCP route to them included).
PROPOSALS_GUIDE_URL = MEETINGS_GUIDE_URL + "#reviewing-proposals"
#: The assignee select's value for "keep the proposed one" (a person the reader may not list keeps their place).
KEEP_ASSIGNEE = "__keep__"

#: The fields of each kind's form, in order: (name, required).
FORM_FIELDS: dict[str, tuple[tuple[str, bool], ...]] = {
    KIND_SUMMARY: (("text", True),),
    KIND_DECISION: (("title", True), ("statement", True), ("rationale", False)),
    KIND_ACTION_ITEM: (("text", True), ("assignee", False), ("due_date", False)),
    KIND_LINK: (("target", True), ("link_type", True)),
}


# ---------------------------------------------------------------------------
# Provenance in words
# ---------------------------------------------------------------------------


def _person(login: str | None) -> str | None:
    """*login* for text, None when nobody (or nobody known) is named."""
    if not login or login == link_provenance.UNKNOWN_PERSON:
        return None
    return link_provenance.person_name(login)


def _agent(p: ProposalProvenanceOut) -> str:
    """The agent's name: its client, its key's label, else its account ("an agent" when hidden)."""
    if p.agent is not None and (p.agent.client or p.agent.key):
        return str(p.agent.client or p.agent.key)
    if p.by and p.by != link_provenance.HIDDEN_PERSON:
        return p.by
    return _("an agent")


def proposer_label(p: ProposalProvenanceOut) -> str:
    """Who proposed it: "Proposed by claude-code on behalf of alex", "Proposed by the project's model (automatic)"."""
    person = _person(p.on_behalf_of)
    if p.origin == "llm":
        if p.acting == prov.ACTING_AUTONOMOUS:
            return _("Proposed by the project's model (automatic)")
        if person:
            return _("Proposed by the project's model (started by %(name)s)") % {"name": person}
        return _("Proposed by the project's model")
    agent = _agent(p)
    if p.acting == prov.ACTING_AUTONOMOUS:
        return _("Proposed by %(agent)s, acting on its own") % {"agent": agent}
    if person:
        return _("Proposed by %(agent)s on behalf of %(name)s") % {"agent": agent, "name": person}
    return _("Proposed by %(agent)s") % {"agent": agent}


def decided_label(p: ProposalProvenanceOut) -> str | None:
    """Who accepted or rejected it ("accepted by priya"), None while it is open."""
    who = _person(p.decided_by) or _("a person")
    if p.confirmation == prov.CONFIRMATION_REJECTED:
        return _("rejected by %(name)s") % {"name": who}
    if p.confirmation == prov.CONFIRMATION_AGENT_CONFIRMED:
        person = _person(p.decided_on_behalf_of)
        if person:
            return _("accepted by %(agent)s on behalf of %(name)s") % {"agent": who, "name": person}
        return _("accepted by %(name)s") % {"name": who}
    if p.confirmation in (prov.CONFIRMATION_CONFIRMED, prov.CONFIRMATION_CHANNEL_UNKNOWN):
        return _("accepted by %(name)s") % {"name": who}
    return None


def proposal_label(p: ProposalProvenanceOut) -> str:
    """Who proposed it and, once decided, who decided it."""
    decided = decided_label(p)
    proposed = proposer_label(p)
    return f"{proposed}, {decided}" if decided else proposed


# ---------------------------------------------------------------------------
# The "Edit and accept" form
# ---------------------------------------------------------------------------


class ProposalFormError(Exception):
    """The form of a proposal cannot be accepted as typed; ``field`` names the field, "" the whole form."""

    def __init__(self, message: str, field: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.field = field


@dataclass(slots=True)
class EditState:
    """A proposal whose form is open: what was typed, and the refusal to show in it."""

    proposal_id: int
    values: dict[str, str] = field(default_factory=dict)
    error: str = ""
    error_field: str = ""
    create_issue: bool = False
    tracker_id: str = ""


def form_values(proposal: ProposalOut) -> dict[str, str]:
    """The form's starting values: the proposal's payload as the reader sees it."""
    payload = proposal.payload
    values = {name: str(payload.get(name) or "") for name, _required in FORM_FIELDS.get(proposal.kind, ())}
    if proposal.kind == KIND_LINK and not values.get("link_type"):
        values["link_type"] = LINK_TYPES[0]
    if values.get("assignee") == link_provenance.HIDDEN_PERSON:
        values["assignee"] = KEEP_ASSIGNEE
    return values


def typed_values(kind: str, form: Mapping[str, Any]) -> dict[str, str]:
    """What the form sent for *kind*'s fields, each trimmed and bounded."""
    return {name: str(form.get(name) or "").strip()[:20_000] for name, _required in FORM_FIELDS.get(kind, ())}


def _check(name: str, value: str, *, required: bool) -> None:
    """Refuse a required field left empty and a link type outside the list."""
    if required and not value:
        raise ProposalFormError(_("This field is required."), name)
    if name == "link_type" and value not in LINK_TYPES:
        raise ProposalFormError(_("Choose what the passages do."), name)


def _edits(kind: str, typed: dict[str, str], payload: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of *typed* that differ from *payload*; an optional field left empty clears it (None)."""
    edits: dict[str, Any] = {}
    for name, required in FORM_FIELDS.get(kind, ()):
        value = typed.get(name, "")
        _check(name, value, required=required)
        if name == "assignee" and value == KEEP_ASSIGNEE:
            continue
        if value != str(payload.get(name) or ""):
            edits[name] = value or None
    return edits


def _tracker(tracker_id: str) -> int:
    if not (tracker_id.isascii() and tracker_id.isdigit() and 0 < int(tracker_id) < 2**31):
        raise ProposalFormError(_("Choose a tracker for the issue."), "tracker_id")
    return int(tracker_id)


def accept_options(
    kind: str, typed: dict[str, str], payload: Mapping[str, Any], *, create_issue: bool, tracker_id: str
) -> AcceptOptions:
    """*typed* (the form's fields) as the edits to *payload*, only the fields that changed; see the module docstring."""
    edits = _edits(kind, typed, payload)
    tracker = _tracker(tracker_id) if create_issue and kind == KIND_ACTION_ITEM else None
    return AcceptOptions(edits=edits or None, issue_tracker_id=tracker)


def assignee_choices(out: MeetingOut, current: str) -> list[tuple[str, str]]:
    """The assignee select of an action item's form: (value, label); the proposed one first when not a participant."""
    choices: list[tuple[str, str]] = []
    logins: set[str] = set()
    for participant in out.participants:
        user = participant.user
        if user is not None and user.login:
            choices.append((user.login, user.name))
            logins.add(user.login.lower())
    if current == KEEP_ASSIGNEE:
        choices.insert(0, (KEEP_ASSIGNEE, _("The proposed person")))
    elif current and current.lower() not in logins:
        choices.insert(0, (current, current))
    return choices


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------


def kind_titles() -> dict[str, str]:
    """The heading of each kind's group of proposals."""
    return {
        KIND_SUMMARY: _("Summary"),
        KIND_DECISION: _("Decisions"),
        KIND_ACTION_ITEM: _("Action items"),
        KIND_LINK: _("Links"),
    }


async def proposals_context(
    db: AsyncSession,
    meeting: Meeting,
    user: User,
    *,
    manage: bool,
    edit: EditState | None = None,
    errors: dict[int, str] | None = None,
    done: str = "",
    focus: int | None = None,
) -> dict[str, Any]:
    """The proposals part of the panel: the review (for the accepted outcomes' labels too) and the form state.

    *focus* is the proposal whose "Edit and accept" button takes focus (after Cancel closed its form).
    """
    review = await review_for(db, meeting, user, manage=manage)
    errors = dict(errors or {})
    open_ids = {p.id for group in review.groups for p in group.items}
    acceptable_ids = {p.id for group in review.groups for p in group.items if can_accept(p)}
    if edit is not None and edit.proposal_id not in acceptable_ids:
        # Its form cannot be shown (decided meanwhile, or blocked): its refusal is shown instead.
        errors.setdefault(edit.proposal_id, edit.error or "")
        edit = None
    errors = {pid: message for pid, message in errors.items() if message}
    # Cancel gives focus back to the proposal's Edit button; with none left to focus, to the section's heading.
    focus_heading = focus is not None and focus not in acceptable_ids
    return {
        "review": review,
        # A refusal of a proposal no longer listed as open (decided meanwhile, or gone) is shown above the list.
        "proposal_stray_errors": [message for pid, message in errors.items() if pid not in open_ids],
        "proposals_open": review.open_count if manage else 0,
        "show_proposals": manage,
        "proposal_label": proposal_label,
        "can_accept_proposal": can_accept,
        "form_values": form_values,
        "assignee_choices": assignee_choices,
        "keep_assignee": KEEP_ASSIGNEE,
        "kind_titles": kind_titles(),
        "bulk_kinds": BULK_KINDS,
        "link_types": LINK_TYPES,
        "proposals_guide_url": PROPOSALS_GUIDE_URL,
        "proposal_edit": edit,
        "proposal_errors": {pid: message for pid, message in errors.items() if pid in open_ids},
        "proposals_done": done,
        "proposal_focus": None if focus_heading else focus,
        "proposal_focus_heading": focus_heading,
        "hidden_person": link_provenance.HIDDEN_PERSON,
    }


async def summary_panel_context(
    db: AsyncSession,
    request: Request,
    user: User,
    project: Project,
    meeting: Meeting,
    out: MeetingOut,
    *,
    manage: bool,
    **state: Any,
) -> dict[str, Any]:
    """What the Summary and outcomes panel needs on its own (the htmx partials redraw it with this)."""
    return {
        "user": user,
        "project": project,
        "meeting": meeting,
        "out": out,
        "can_manage": manage,
        "meeting_url": f"/projects/{project.key}/meetings/{meeting.number}/",
        "meeting_api_url": f"/api/v1/projects/{project.key}/meetings/{meeting.number}/",
        "has_player": plays(meeting),
        **await markers_context(db, meeting, user),
        **await selection_context(db, request, user, project, meeting, out, manage=manage),
        **await proposals_context(db, meeting, user, manage=manage, **state),
    }
