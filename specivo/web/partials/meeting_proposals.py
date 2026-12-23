"""htmx partials of the Summary and outcomes tab: review a meeting's proposals without leaving the page.

Each answer is the tab's panel drawn again (``pages/meetings/_summary_panel.html``),
which swaps itself in place, plus the tab's open count (an out-of-band swap):

- ``GET /projects/{key}/meetings/{n}/summary-panel/``: the panel;
  ``?edit={id}`` opens the "Edit and accept" form of proposal *id*.
- ``POST .../proposals/{id}/accept/``: accept it as proposed, or, with
  ``mode=edit``, with the form's fields (only the changed ones are sent as
  edits) and for an action item ``create_issue`` with ``tracker_id``.
- ``POST .../proposals/{id}/reject/``: reject it.
- ``POST .../proposals/accept-all/`` (``kind``, ``ids``): accept the open
  proposals of a kind that the page listed (``meeting_proposal_review.accept_all``);
  one proposed after the page was drawn stays open.

Access is the meeting page's (``meeting_lookup.find_meeting``: 404 for a
meeting the reader may not open); the writes need ``manage_meetings`` (403)
and go through the same services as the REST routes, so every rule of
``meeting_proposal_accept`` applies. A refusal (409 ``proposal_stale``,
``proposal_redacted``, ``already_decided``, 422 for a field, 404 for a
proposal gone) is shown next to the proposal, in a panel answered with 200,
and the savepoint leaves nothing of the attempt behind. Before that panel is
drawn the meeting is found again with the role cache dropped, so a reader who
lost the meeting meanwhile gets 404, not its panel.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.models.issue import Issue
from specivo.models.meeting_proposal import KIND_ACTION_ITEM, KIND_DECISION, KIND_LINK, KIND_SUMMARY, STATUS_PROPOSED
from specivo.services import meeting_proposal_accept, meeting_proposal_reads
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_proposal_payloads import OPEN_PROPOSALS_MAX
from specivo.services.meeting_proposal_review import BulkOutcome, accept_all, can_accept
from specivo.services.meeting_proposal_service import get_proposal, proposal_not_found
from specivo.services.meeting_service import MeetingService
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.web.deps import ProjectForReader, WebUser
from specivo.web.meeting_pages_base import can_manage, render
from specivo.web.meeting_proposal_view import (
    EditState,
    ProposalFormError,
    accept_options,
    form_values,
    summary_panel_context,
    typed_values,
)

if TYPE_CHECKING:
    from specivo.models.meeting import Meeting
    from specivo.models.meeting_proposal import MeetingProposal
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-meetings"], include_in_schema=False)
_meetings = MeetingService()

_BASE = "/projects/{project_key}/meetings/{number}"
PANEL_TEMPLATE = "pages/meetings/_summary_panel.html"


def _accepted_message(kind: str, issue_ref: str | None) -> str:
    if kind == KIND_ACTION_ITEM and issue_ref:
        return _("Action item accepted, and issue %(ref)s created. It is listed under Action items.") % {
            "ref": issue_ref
        }
    messages = {
        KIND_SUMMARY: _("Summary accepted. It is shown under Summary."),
        KIND_DECISION: _("Decision accepted. It is listed under Decisions."),
        KIND_ACTION_ITEM: _("Action item accepted. It is listed under Action items."),
        KIND_LINK: _("Link accepted. It shows on the passage in the transcript."),
    }
    return messages.get(kind, _("Accepted."))


def _gone() -> str:
    return _("This proposal is no longer available. It may have been decided or its target removed.")


def _refusal(exc: AppError) -> str:
    """A refusal of the services in the reader's words: the proposal itself gone reads as such, the rest as said."""
    gone = isinstance(exc, NotFoundError) and exc.message == proposal_not_found().message
    return _gone() if gone else exc.message


async def _recheck(request: Request, db: AsyncSession, user: User, project: Project, number: int) -> Meeting:
    """The meeting found again after a refusal, with the role cache dropped: a reader who lost it meanwhile gets 404.

    The permission answers live in the session's role cache (``permission_service``); nothing is kept on the
    request, so clearing that cache makes ``find_meeting`` read the memberships and the meeting afresh.
    """
    clear_role_cache(db)
    _project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    await db.refresh(meeting)
    return meeting


async def _panel(
    request: Request, db: AsyncSession, user: User, project: Project, meeting: Meeting, **state: Any
) -> Response:
    """The panel drawn again for *user*, with the form state *state* (``edit``, ``errors``, ``done``)."""
    manage = await can_manage(db, user, project, request)
    out = (await _meetings.to_out(db, project, [meeting], user))[0]
    context = await summary_panel_context(db, request, user, project, meeting, out, manage=manage, **state)
    return render(request, PANEL_TEMPLATE, {**context, "panel_swap": True})


async def _issue_ref(db: AsyncSession, issue_id: int | None) -> str | None:
    if issue_id is None:
        return None
    issue = await db.get(Issue, issue_id)
    return issue.display_key if issue is not None else None


@router.get(f"{_BASE}/summary-panel/", response_class=HTMLResponse)
async def summary_panel(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    edit: int | None = Query(None, gt=0, le=MAX_DB_INT),
    focus: int | None = Query(None, gt=0, le=MAX_DB_INT),
) -> Response:
    """The panel; ``edit`` opens a proposal's form (for a reader who may review, and a proposal they see).

    ``focus`` (after Cancel) gives focus back to that proposal's "Edit and accept" button.
    """
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    state: dict[str, Any] = {"focus": focus}
    if edit is not None and await can_manage(db, user, project, request):
        try:
            proposal = await get_proposal(db, meeting, edit)
        except NotFoundError:
            proposal = None
        shown = await meeting_proposal_reads.proposals_out(db, user, [proposal]) if proposal is not None else []
        if not shown or shown[0].status != STATUS_PROPOSED:
            state["errors"] = {edit: _gone()}
        elif not can_accept(shown[0]):
            state["errors"] = {edit: _("This proposal cannot be accepted as it is: see the note next to it.")}
        else:
            state["edit"] = EditState(proposal_id=edit, values=form_values(shown[0]))
    return await _panel(request, db, user, project, meeting, **state)


async def _accept_from_form(
    db: AsyncSession, meeting: Meeting, proposal: MeetingProposal, user: User, form: Any
) -> tuple[MeetingProposal | None, EditState | None]:
    """Accept *proposal* with what *form* holds; the form's state to show again when it is refused."""
    typed = typed_values(proposal.kind, form)
    create_issue = str(form.get("create_issue") or "") == "1"
    tracker_id = str(form.get("tracker_id") or "").strip()[:12]
    state = EditState(proposal.id, typed, create_issue=create_issue, tracker_id=tracker_id)
    try:
        options = accept_options(
            proposal.kind, typed, proposal.payload, create_issue=create_issue, tracker_id=tracker_id
        )
    except ProposalFormError as exc:
        state.error, state.error_field = exc.message, exc.field
        return None, state
    try:
        async with db.begin_nested():
            accepted = await meeting_proposal_accept.accept(db, meeting, proposal.id, user, options)
    except ValidationError as exc:
        state.error, state.error_field = exc.message, _field_name(exc)
        return None, state
    except AppError as exc:
        # Stale, redacted, decided meanwhile: what was typed stays in the form, with the reason.
        state.error = _refusal(exc)
        return None, state
    return accepted, None


def _field_name(exc: ValidationError) -> str:
    """The form field a service's ``field`` names (``edits.target`` is ``target``)."""
    name = str(getattr(exc, "field", "") or "")
    return name.removeprefix("edits.").removeprefix("edits")


@router.post(f"{_BASE}/proposals/{{proposal_id}}/accept/", response_class=HTMLResponse)
async def accept_partial(
    request: Request,
    number: int,
    proposal_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Accept a proposal, as proposed or as edited in its form; the panel comes back either way."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    form = await request.form()
    try:
        proposal = await get_proposal(db, meeting, proposal_id)
        if str(form.get("mode") or "") == "edit":
            accepted, edit = await _accept_from_form(db, meeting, proposal, user, form)
            if accepted is None:
                meeting = await _recheck(request, db, user, project, number)
                return await _panel(request, db, user, project, meeting, edit=edit)
        else:
            async with db.begin_nested():
                accepted = await meeting_proposal_accept.accept(db, meeting, proposal_id, user)
    except AppError as exc:
        meeting = await _recheck(request, db, user, project, number)
        return await _panel(request, db, user, project, meeting, errors={proposal_id: _refusal(exc)})
    done = _accepted_message(accepted.kind, await _issue_ref(db, accepted.result_issue_id))
    await db.refresh(meeting)
    return await _panel(request, db, user, project, meeting, done=done)


@router.post(f"{_BASE}/proposals/{{proposal_id}}/reject/", response_class=HTMLResponse)
async def reject_partial(
    request: Request,
    number: int,
    proposal_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Reject a proposal; it moves under "Rejected"."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    try:
        async with db.begin_nested():
            await meeting_proposal_accept.reject(db, meeting, proposal_id, user)
    except AppError as exc:
        meeting = await _recheck(request, db, user, project, number)
        return await _panel(request, db, user, project, meeting, errors={proposal_id: _refusal(exc)})
    done = _("Proposal rejected. It is listed under Rejected.")
    return await _panel(request, db, user, project, meeting, done=done)


@router.post(f"{_BASE}/proposals/accept-all/", response_class=HTMLResponse)
async def accept_all_partial(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Accept every open proposal of one kind; the ones refused keep their place with the reason."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    form = await request.form()
    kind = str(form.get("kind") or "")
    outcome = await accept_all(db, meeting, kind, user, _shown_ids(form.getlist("ids")))
    if outcome.refused:
        meeting = await _recheck(request, db, user, project, number)
    else:
        await db.refresh(meeting)
    return await _panel(request, db, user, project, meeting, errors=outcome.refused, done=_bulk_message(outcome))


def _shown_ids(raw: list[Any]) -> set[int]:
    """The proposal ids the page's "Accept all" form listed; anything else is ignored."""
    ids = {str(value).strip() for value in raw[: OPEN_PROPOSALS_MAX + 1]}
    return {int(v) for v in ids if v.isascii() and v.isdigit() and 0 < int(v) <= MAX_DB_INT}


def _bulk_message(outcome: BulkOutcome) -> str:
    accepted = outcome.accepted
    parts = [ngettext("%(n)d proposal accepted.", "%(n)d proposals accepted.", accepted) % {"n": accepted}]
    refused = len(outcome.refused)
    if refused:
        parts.append(
            ngettext(
                "%(n)d could not be accepted; the reason is shown on it.",
                "%(n)d could not be accepted; the reason is shown on each.",
                refused,
            )
            % {"n": refused}
        )
    if outcome.newer:
        parts.append(
            ngettext(
                "%(n)d new since the page was loaded: left open for you to review.",
                "%(n)d new since the page was loaded: left open for you to review.",
                outcome.newer,
            )
            % {"n": outcome.newer}
        )
    if outcome.skipped:
        parts.append(
            ngettext(
                "%(n)d left open: the transcript changed since it was proposed.",
                "%(n)d left open: the transcript changed since they were proposed.",
                outcome.skipped,
            )
            % {"n": outcome.skipped}
        )
    return " ".join(parts)
