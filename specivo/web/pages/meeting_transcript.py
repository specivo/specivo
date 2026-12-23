"""The import dialog and the speaker mapping screen of a meeting.

- ``POST /projects/{key}/meetings/{n}/import/preview/``: the dialog's
  Preview; answers the report (``pages/meetings/_import_preview.html``):
  the counts, the warnings by code with their lines, the first passages, the
  speakers found with who they would be, or the fatal errors with their
  lines and no Import button. Nothing is stored.
- ``POST /{n}/import/``: Import. Stored, it sends the browser on (htmx:
  ``HX-Redirect``; else 303): to the speaker mapping screen when labels are
  left unmapped, else back to the meeting. A refusal the person can act on
  (fatal errors, a replace that would remove linked passages, a size limit)
  answers the report again, with a confirmation checkbox for each consequence
  still unconfirmed (``force_links``, ``force_redactions``).
- ``POST /{n}/speech/{job}/preview/`` and ``POST /{n}/speech/{job}/import/``:
  the same two steps for a transcript of the speech service waiting on its
  job (``services.speech.pending_imports``); the report's Import posts to the
  job, the form carries only the mode and the confirmations.
- ``GET /{n}/speakers/``: the speaker mapping screen; every reader of the
  meeting may see it, only ``manage_meetings`` maps.
- ``POST /{n}/speakers/{id}/``: map one label (``target``, see
  ``services.meeting_speaker_pages``); answers the row
  (``pages/meetings/_speaker_row.html``) for htmx, else 303 to the screen.
- ``GET /{n}/speakers/people/``: the "mapped to" suggestions as JSON.

Access is the meeting pages': a meeting the reader may not open is 404 on
every route, a write without ``manage_meetings`` 403. The import routes run
the transcript access check (``transcript_access.authorize``) before they
read the body, and the import runs it again under the meeting's lock. Labels
and passage text are plain text, printed escaped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from specivo.conversations import api as conversations
from specivo.core.app_url import prefixed
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, ValidationError
from specivo.services import transcript_access
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_speaker_pages import SpeakerPages, SpeakerRow
from specivo.services.meeting_transcript_import import ImportDone, ImportPreview, TranscriptImportPages
from specivo.services.permission_service import Permission, check_permission
from specivo.services.speech import pending_imports
from specivo.web.deps import ProjectForReader, WebUser, get_templates, redirect_to
from specivo.web.meeting_form import MAX_DB_INT
from specivo.web.meeting_view import clock, import_limits, plays, seek_of, speaker_hue
from specivo.web.transcript_import_form import read_import_choice, read_import_form

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project

router = APIRouter(tags=["web-meetings"], include_in_schema=False)

_imports = TranscriptImportPages()
_speaker_pages = SpeakerPages()
_HEADERS = {"Cache-Control": "private, no-store"}
_NOTICES = frozenset({"imported"})


def _meeting_url(project: Project, meeting: Meeting) -> str:
    return f"/projects/{project.key}/meetings/{meeting.number}/"


def _render(request: Request, template: str, context: dict[str, Any]) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context)
    response.headers.update(_HEADERS)
    return response


def _go(request: Request, url: str) -> Response:
    """Send the browser to *url*: an htmx request with ``HX-Redirect``, a plain form with 303."""
    if request.headers.get("hx-request"):
        return Response(status_code=204, headers={"HX-Redirect": prefixed(url), **_HEADERS})
    return redirect_to(url, 303)


# ---------------------------------------------------------------------------
# Import dialog
# ---------------------------------------------------------------------------


async def _read(request: Request, db: AsyncSession) -> conversations.TranscriptUpload | ImportPreview:
    """The posted transcript, or the preview that says why it could not be read (size, a missing field)."""
    await conversations.release_connection(db)  # no pooled connection is held while the body arrives
    try:
        return await read_import_form(request)
    except AppError as exc:
        return ImportPreview(problem=exc.message, problem_field=exc.field or "")


def _preview_response(
    request: Request,
    project: Project,
    meeting: Meeting,
    preview: ImportPreview,
    mode: str = "replace",
    speech_job_id: int | None = None,
) -> Response:
    """The dialog's report; for a speech transcript waiting on job *speech_job_id*, Import posts to that job."""
    url = _meeting_url(project, meeting)
    speech = speech_job_id is not None
    return _render(
        request,
        "pages/meetings/_import_preview.html",
        {
            "project": project,
            "meeting": meeting,
            "preview": preview,
            "mode": mode,
            "meeting_url": url,
            "import_url": f"{url}speech/{speech_job_id}/import/" if speech else f"{url}import/",
            "result_target": "#sp-speech-import-result" if speech else "#sp-import-result",
            "clock": clock,
        },
    )


@router.post("/projects/{project_key}/meetings/{number}/import/preview/", response_class=HTMLResponse)
async def import_preview(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Parse the posted transcript and show what an import would store; nothing is stored."""
    project, meeting = await transcript_access.authorize(db, project.key, number, user, request)
    upload = await _read(request, db)
    if isinstance(upload, ImportPreview):
        return _preview_response(request, project, meeting, upload)
    preview = await _imports.preview(db, meeting, user, upload)
    return _preview_response(request, project, meeting, preview, upload.mode)


@router.post("/projects/{project_key}/meetings/{number}/import/", response_model=None)
async def import_transcript(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Import the posted transcript; then the speaker screen when labels are unmapped, else the meeting."""
    project, meeting = await transcript_access.authorize(db, project.key, number, user, request)
    upload = await _read(request, db)
    if isinstance(upload, ImportPreview):
        return _preview_response(request, project, meeting, upload)
    outcome = await _imports.import_(db, meeting, user, upload, request)
    if not isinstance(outcome, ImportDone):
        return _preview_response(request, project, meeting, outcome, upload.mode)
    url = _meeting_url(project, meeting)
    return _go(request, url + ("speakers/?notice=imported" if outcome.unmapped else "?notice=imported"))


# ---------------------------------------------------------------------------
# A speech transcript waiting for an import
# ---------------------------------------------------------------------------


async def _speech_choice(request: Request, db: AsyncSession) -> tuple[str, bool, bool]:
    """The dialog's choices, read with no pooled connection held (a few KB at most)."""
    await conversations.release_connection(db)
    return await read_import_choice(request)


@router.post("/projects/{project_key}/meetings/{number}/speech/{job_id}/preview/", response_class=HTMLResponse)
async def speech_import_preview(
    request: Request,
    number: int,
    job_id: Annotated[int, Path(ge=1, le=MAX_DB_INT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Show what importing the speech service's waiting transcript would store; nothing is stored."""
    project, meeting = await transcript_access.authorize(db, project.key, number, user, request)
    mode, _links, _redactions = await _speech_choice(request, db)
    job = await pending_imports.pending_job(db, meeting, job_id, user)
    preview = await _imports.preview(db, meeting, user, pending_imports.upload_of(job, mode))
    return _preview_response(request, project, meeting, preview, mode, job_id)


@router.post("/projects/{project_key}/meetings/{number}/speech/{job_id}/import/", response_model=None)
async def speech_import(
    request: Request,
    number: int,
    job_id: Annotated[int, Path(ge=1, le=MAX_DB_INT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Import the waiting speech transcript (replace or append); then the speakers or the meeting."""
    project, meeting = await transcript_access.authorize(db, project.key, number, user, request)
    mode, force_links, force_redactions = await _speech_choice(request, db)
    job = await pending_imports.pending_job(db, meeting, job_id, user)
    upload = pending_imports.upload_of(job, mode, force_links=force_links, force_redactions=force_redactions)
    outcome = await _imports.import_(db, meeting, user, upload, request)
    if not isinstance(outcome, ImportDone):
        return _preview_response(request, project, meeting, outcome, mode, job_id)
    await pending_imports.mark_imported(db, job, meeting, user, mode, outcome.result.imported)
    await db.commit()
    url = _meeting_url(project, meeting)
    return _go(request, url + ("speakers/?notice=imported" if outcome.unmapped else "?notice=imported"))


# ---------------------------------------------------------------------------
# Speaker mapping
# ---------------------------------------------------------------------------


def _row_context(project: Project, meeting: Meeting, can_manage: bool) -> dict[str, Any]:
    return {
        "project": project,
        "meeting": meeting,
        "can_manage": can_manage,
        "meeting_url": _meeting_url(project, meeting),
        "has_player": plays(meeting),
        "seek": lambda passage: seek_of(passage, meeting.media_offset_ms or 0),
        "hue": speaker_hue,
        "clock": clock,
        "people_url": _meeting_url(project, meeting) + "speakers/people/",
    }


@router.get("/projects/{project_key}/meetings/{number}/speakers/", response_class=HTMLResponse)
async def speakers_page(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
) -> Response:
    """The meeting's speaker labels and who each one is."""
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    rows, total = await _speaker_pages.rows(db, meeting, user)
    can_manage = await check_permission(user, project.id, Permission.MANAGE_MEETINGS, db, request)
    out_media = plays(meeting)  # no stream URL for a recording that is download only
    return _render(
        request,
        "pages/meetings/speakers.html",
        {
            **_row_context(project, meeting, can_manage),
            "user": user,
            "active_project": project,
            "active_page": "meetings",
            "rows": rows,
            "total": total,
            "unmapped": sum(1 for row in rows if row.unmapped),
            "notice": notice if notice in _NOTICES else "",
            "media_url": f"/api/v1/projects/{project.key}/meetings/{meeting.number}/media/stream/" if out_media else "",
            **import_limits(),
        },
    )


@router.post("/projects/{project_key}/meetings/{number}/speakers/{speaker_id}/", response_model=None)
async def speaker_map(
    request: Request,
    number: int,
    speaker_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Map one label to the person the form's ``target`` names; answers the row."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    raw = (await request.form()).get("target")
    error = ""
    try:
        async with db.begin_nested():
            row: SpeakerRow = await _speaker_pages.map(
                db, meeting, speaker_id, raw if isinstance(raw, str) else "", user
            )
    except ValidationError as exc:
        if not request.headers.get("hx-request"):
            raise  # a plain form gets the usual error page rather than a silent redirect
        error = exc.message
        rows, _total = await _speaker_pages.rows(db, meeting, user, speaker_id=speaker_id)
        row = rows[0]
    if not request.headers.get("hx-request"):
        return redirect_to(_meeting_url(project, meeting) + "speakers/", 303)
    return _render(
        request,
        "pages/meetings/_speaker_row.html",
        {**_row_context(project, meeting, True), "row": row, "error": error, "saved": not error},
    )


@router.get("/projects/{project_key}/meetings/{number}/speakers/people/", response_model=None)
async def speaker_people(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: str = Query("", max_length=200),
    offset: int = Query(0, ge=0, le=500),
    limit: int = Query(20, ge=1, le=50),
) -> Response:
    """The "mapped to" suggestions: ``[{value, label, group}]``, participants first."""
    project, meeting = await find_meeting(db, project.key, number, user, Permission.MANAGE_MEETINGS, request=request)
    choices = await _speaker_pages.people(db, project, meeting, user, q, offset, limit)
    body = [{"value": c.value, "label": c.label, "group": c.group} for c in choices]
    return JSONResponse(body, headers=_HEADERS)
