"""The meeting page's speech panel: job status (polled), Transcribe and Convert.

- ``GET /projects/{key}/meetings/{n}/speech/``: the panel
  (``pages/meetings/_speech_panel.html``); ``?part=jobs`` only its status
  part, which the page polls while a job is open. The answer that finds no
  job open any more carries ``HX-Trigger: sp-speech-ended``: the panel then
  loads itself once more (the actions and "How was this transcript made"
  follow the job's end) and the polling stops.
- ``POST /{n}/speech/transcribe/`` and ``POST /{n}/speech/convert/``: start
  a job through ``meeting_jobs.submit``, the REST route's service, with
  ``confirm_restricted`` from the confirmation dialog of a restricted
  meeting. htmx gets the panel back, with the refusal's message next to the
  actions when the service refused; a plain form goes back to the meeting.

Access is the meeting pages': a meeting the reader may not open is 404, a
start without ``manage_meetings`` 403. Browser sessions only (web pages take
no API key), CSRF-checked like every form. No transcript text is shown.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from specivo.api.v1.transcript_upload import read_body
from specivo.conversations import api as conversations
from specivo.core.after_commit import has_uncommitted_work
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.services.meeting_lookup import find_meeting
from specivo.services.speech import meeting_jobs
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.meeting_pages_base import can_manage, nav, render
from specivo.web.speech_view import SENT, panel_context, refusal_message, speech_panel, start_message

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-meetings"], include_in_schema=False)

#: The event the status part sends when no job is open any more.
ENDED_EVENT = "sp-speech-ended"


def _meeting_url(project: Project, meeting: Meeting) -> str:
    return f"/projects/{project.key}/meetings/{meeting.number}/"


async def _panel_response(
    request: Request,
    db: AsyncSession,
    user: User,
    project: Project,
    meeting: Meeting,
    *,
    part: str = "panel",
    error: str = "",
    notice: str = "",
) -> Response:
    manage = await can_manage(db, user, project, request)
    url = _meeting_url(project, meeting)
    panel = await speech_panel(db, user, project, meeting, url + "speech/", manage=manage, error=error, notice=notice)
    template = "pages/meetings/_speech_jobs.html" if part == "jobs" else "pages/meetings/_speech_panel.html"
    context = {
        **nav(user, project),
        "meeting": meeting,
        "meeting_url": url,
        "speech_live": True,
        # The poll that finds no job open any more also tells the page's live region how they ended.
        "speech_ended": part == "jobs" and not panel.polling,
        **panel_context(panel),
    }
    response = render(request, template, context)
    if part == "jobs" and not panel.polling:
        response.headers["HX-Trigger"] = ENDED_EVENT
    return response


#: A start's form: the CSRF token and the restricted-meeting confirmation, nothing else.
START_BODY_BYTES = 2 * 1024
_START_FIELDS = 4


async def _confirmed(request: Request) -> bool:
    """Whether the start's form confirms a restricted meeting; a bounded, slow-client-safe read (413, 408, 422)."""
    body = await read_body(request, START_BODY_BYTES)
    try:
        fields = parse_qs(body.decode("utf-8", "replace"), max_num_fields=_START_FIELDS)
    except ValueError as exc:
        raise ValidationError(_("The form is not valid.")) from exc
    return fields.get("confirm_restricted", [""])[0] == "1"


@router.get("/projects/{project_key}/meetings/{number}/speech/", response_class=HTMLResponse)
async def speech_panel_part(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    part: Literal["panel", "jobs"] = Query("panel"),
) -> Response:
    """The speech panel of the meeting, or (``part=jobs``) its status part only."""
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    return await _panel_response(request, db, user, project, meeting, part=part)


@router.post("/projects/{project_key}/meetings/{number}/speech/{kind}/", response_model=None)
async def speech_start(
    request: Request,
    number: int,
    kind: Literal["transcribe", "convert"],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Start a transcription or a conversion of the meeting's recording; the panel back (htmx)."""
    project_key = project.key
    project, meeting = await find_meeting(db, project_key, number, user, request=request)
    if not await can_manage(db, user, project, request):
        raise HTTPException(status_code=403, detail="Permission denied")
    # The dependencies and the checks above hold a pooled connection: give it back before the body
    # arrives at the client's pace (objects stay loaded across the commit), then read a few bytes at most.
    if not has_uncommitted_work(db):
        await conversations.release_connection(db)
    confirm = await _confirmed(request)
    error = notice = ""
    code = SENT
    try:
        # A savepoint: a refusal leaves the session's objects as they were (a full rollback would expire them).
        async with db.begin_nested():
            await meeting_jobs.submit(db, project, meeting, user, kind, confirm_restricted=confirm, request=request)
        await db.commit()
        notice = start_message(True)
    except NotFoundError, PermissionDeniedError:
        # Lost access meanwhile (made restricted, removed, deleted): a 404 or 403, never the panel.
        raise
    except AppError as exc:
        code = exc.code
        error = refusal_message(exc.code, exc.message)
    if not request.headers.get("hx-request"):
        # Without htmx the page loads again: the outcome travels as a code, shown by the panel.
        return redirect_to(
            f"/projects/{project_key}/meetings/{number}/?{urlencode({'speech': code})}#sp-speech-panel", 303
        )
    return await _panel_response(request, db, user, project, meeting, error=error, notice=notice)
