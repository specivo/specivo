"""Meeting series pages: the project's series, one series with its next meetings and agenda, and the series form.

- ``/projects/{key}/meeting-series/``: the series the reader may open, by
  name, each with its rule in words and its next meeting.
- ``/projects/{key}/meeting-series/new/`` and ``/{id}/edit/``: the form
  (:mod:`specivo.web.meeting_series_form`), with the recurrence controls of
  the recurring task form (``components/_recurrence_controls.html``); a form
  that fails validation comes back with what was typed and the errors (422).
- ``/projects/{key}/meeting-series/{id}/``: the rule, the next occurrences
  (Prepare opens or creates the occurrence's meeting; Cancel this one), the
  agenda of the next occurrence that is not cancelled (``?agenda=`` another
  occurrence), the past meetings with their transcript status, and the
  remembered speakers.
- ``GET /{id}/agenda/?occurrence_at=``: the agenda block alone (htmx).
- ``POST /{id}/occurrences/`` (``occurrence_at``, ``action`` = ``prepare`` or
  ``cancel``) and ``POST /{id}/speakers/{memory_id}/delete/``.
- ``GET /projects/{key}/meeting-series/topics/?q=``: the standing topic
  picker's suggestions, issues of the project the writer may see.

Access is decided as on the REST routes (``meeting_series_access``): with
the module off, without ``view_meetings``, or for a series the reader may
not open, every page is 404; writing needs ``manage_meetings`` (403) and
the pages show no write control without it. Every answer is ``private,
no-store``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.meeting import VISIBILITIES
from specivo.services.issue_service import IssueService
from specivo.services.meeting_access import require_access
from specivo.services.meeting_series_access import get_for_reader
from specivo.services.meeting_series_memory import forget
from specivo.services.meeting_series_pages import MeetingSeriesPageService
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.permission_service import Permission
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.meeting_form import MAX_DB_INT, FormError
from specivo.web.meeting_pages_base import TIMEZONES, can_manage, default_zone, nav, render, save
from specivo.web.meeting_series_form import (
    WEEKDAYS,
    SeriesForm,
    blank_form,
    form_from_series,
    read_form,
    service_errors,
    to_create,
    to_update,
)
from specivo.web.meeting_series_view import occurrence_at_value, occurrence_rows, rule_text
from specivo.web.meeting_view import when, when_at

if TYPE_CHECKING:
    from specivo.models.meeting_series import MeetingSeries
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting_series import MeetingSeriesOut
    from specivo.web.meeting_view import When

router = APIRouter(tags=["web-meeting-series"], include_in_schema=False)

_series = MeetingSeriesService()
_pages = MeetingSeriesPageService()
_issues = IssueService()

_NOTICES = frozenset({"created", "saved", "cancelled", "forgotten"})
_ERRORS = {
    "series_disabled": "disabled",
    "not_an_occurrence": "occurrence",
}
SeriesId = Annotated[int, Path(ge=1, le=MAX_DB_INT)]


def list_path(key: str) -> str:
    return f"/projects/{key}/meeting-series/"


def series_path(key: str, series_id: int) -> str:
    return f"/projects/{key}/meeting-series/{series_id}/"


async def _find(
    db: AsyncSession,
    user: User,
    project: Project,
    series_id: int,
    request: Request,
    permission: Permission = Permission.VIEW_MEETINGS,
) -> MeetingSeries:
    """The series the reader may open (404, audited for an agent stopped by its person on a write), then 403."""
    await require_access(db, user, project, request=request)
    reading = permission is Permission.VIEW_MEETINGS
    series = await get_for_reader(db, project, series_id, user, audit_as=None if reading else permission)
    if not reading:
        await require_access(db, user, project, permission, request=request)
    return series


def _when_next(out: MeetingSeriesOut, user: User) -> When | None:
    """The series' next meeting in the reader's zone, with the series' own time beside it."""
    if out.next_occurrence_at is None:
        return None
    return when_at(out.next_occurrence_at, None, out.timezone, user.timezone)


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/meeting-series/", response_class=HTMLResponse)
async def series_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The project's series the reader may open, by name; a restricted series of others is left out."""
    await require_access(db, user, project, request=request)
    items, total = await _pages.list_page(db, project, user, utcnow())
    rows = [{"out": out, "rule": rule_text(out), "next": _when_next(out, user)} for out in items]
    return render(
        request,
        "pages/meetings/series_list.html",
        {
            **nav(user, project),
            "rows": rows,
            "total": total,
            "can_manage": await can_manage(db, user, project, request),
            "zone": user.timezone or "UTC",
        },
    )


@router.get("/projects/{project_key}/meeting-series/topics/", response_model=None)
async def topic_search(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: str = Query("", max_length=100),
    offset: int = Query(0, ge=0, le=10_000),
    limit: int = Query(20, ge=1, le=50),
) -> JSONResponse:
    """Standing topic suggestions: issues of this project the writer may see (``filterCombobox`` kind ``issue``)."""
    await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
    rows = await _issues.autocomplete(db, q, user, limit=limit, project_keys={project.key}, offset=offset)
    response = JSONResponse([{"key": r["key"], "subject": r["subject"]} for r in rows])
    response.headers["Cache-Control"] = "private, no-store"
    return response


# ---------------------------------------------------------------------------
# The form
# ---------------------------------------------------------------------------


async def _render_form(
    request: Request,
    user: User,
    project: Project,
    form: SeriesForm,
    *,
    series: MeetingSeries | None = None,
    errors: dict[str, str] | None = None,
) -> Response:
    action = series_path(project.key, series.id) + "edit/" if series is not None else list_path(project.key) + "new/"
    return render(
        request,
        "pages/meetings/series_form.html",
        {
            **nav(user, project),
            "series": series,
            "form": form,
            "errors": errors or {},
            "action": action,
            "visibilities": VISIBILITIES,
            "timezones": TIMEZONES,
            "weekdays": WEEKDAYS,
        },
        status_code=422 if errors else 200,
    )


@router.get("/projects/{project_key}/meeting-series/new/", response_class=HTMLResponse)
async def series_new(
    request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """The form of a new series; its zone is the reader's."""
    await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
    return await _render_form(request, user, project, blank_form(await default_zone(db, user)))


@router.post("/projects/{project_key}/meeting-series/new/", response_model=None)
async def series_create(
    request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Create the series the form describes and open it; a form with errors comes back (422)."""
    await require_access(db, user, project, Permission.MANAGE_MEETINGS, request=request)
    form = read_form(await request.form())
    try:
        data = to_create(form)
        series = await save(db, lambda: _series.create(db, project, data, user), service_errors)
    except FormError as exc:
        return await _render_form(request, user, project, form, errors=exc.errors)
    return redirect_to(series_path(project.key, series.id) + "?notice=created", 303)


async def _out(db: AsyncSession, project: Project, series: MeetingSeries, user: User) -> MeetingSeriesOut:
    return (await _series.to_out(db, project, [series], user, utcnow()))[0]


@router.get("/projects/{project_key}/meeting-series/{series_id}/edit/", response_class=HTMLResponse)
async def series_edit(
    request: Request, series_id: SeriesId, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """The form of an existing series, with its start in its own zone."""
    series = await _find(db, user, project, series_id, request, Permission.MANAGE_MEETINGS)
    form = form_from_series(await _out(db, project, series, user))
    return await _render_form(request, user, project, form, series=series)


@router.post("/projects/{project_key}/meeting-series/{series_id}/edit/", response_model=None)
async def series_update(
    request: Request, series_id: SeriesId, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Save the form; a stale ``lock_version`` or an invalid field brings the form back with the values typed."""
    series = await _find(db, user, project, series_id, request, Permission.MANAGE_MEETINGS)
    out = await _out(db, project, series, user)
    hidden = sum(1 for p in out.participants if p.user is not None and p.user.id is None)
    form = read_form(await request.form(), hidden_people=hidden)
    try:
        data = to_update(form)
        await save(db, lambda: _series.update(db, project, series, data, user), service_errors)
    except FormError as exc:
        # A rolled-back savepoint expires what it flushed: load the series again before showing it.
        await db.refresh(series)
        return await _render_form(request, user, project, form, series=series, errors=exc.errors)
    return redirect_to(series_path(project.key, series_id) + "?notice=saved", 303)


# ---------------------------------------------------------------------------
# The series page
# ---------------------------------------------------------------------------


def _agenda_at(raw: str) -> datetime | None:
    """The ``agenda`` occurrence of the URL; 422 for anything that is not an instant."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError(_("Choose an occurrence from the list."), field="agenda") from None


@router.get("/projects/{project_key}/meeting-series/{series_id}/", response_class=HTMLResponse)
async def series_detail(
    request: Request,
    series_id: SeriesId,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    agenda: str = Query("", max_length=40),
    notice: str = Query("", max_length=20),
    error: str = Query("", max_length=20),
) -> Response:
    """One series; a series the reader may not open is 404, like one that does not exist."""
    series = await _find(db, user, project, series_id, request)
    page = await _pages.page(db, project, series, user, utcnow(), _agenda_at(agenda))
    return render(
        request,
        "pages/meetings/series_detail.html",
        {
            **nav(user, project),
            "series": series,
            "page": page,
            "out": page.out,
            "rule": rule_text(page.out),
            "occurrences": occurrence_rows(page.occurrences, page.out.timezone, user.timezone),
            "agenda": page.agenda,
            "agenda_at": occurrence_at_value(page.agenda.occurrence_at)
            if page.agenda is not None and page.agenda.occurrence_at is not None
            else "",
            "agenda_when": when_at(page.agenda.occurrence_at, None, page.out.timezone, user.timezone)
            if page.agenda is not None and page.agenda.occurrence_at is not None
            else None,
            "past": [{"meeting": m, "when": when(m, user.timezone)} for m in page.past],
            "past_total": page.past_total,
            "speakers": page.speakers,
            "series_url": series_path(project.key, series.id),
            "can_manage": await can_manage(db, user, project, request),
            "notice": notice if notice in _NOTICES else "",
            "error": error if error in _ERRORS.values() else "",
            "zone": user.timezone or "UTC",
        },
    )


@router.get("/projects/{project_key}/meeting-series/{series_id}/agenda/", response_class=HTMLResponse)
async def series_agenda_partial(
    request: Request,
    series_id: SeriesId,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    occurrence_at: str = Query("", max_length=40),
) -> Response:
    """The agenda block of one occurrence (the next one by default), as the series page shows it."""
    series = await _find(db, user, project, series_id, request)
    agenda = await _pages.agenda(db, project, series, user, utcnow(), _agenda_at(occurrence_at))
    return render(
        request,
        "pages/meetings/_agenda.html",
        {
            "project": project,
            "user": user,
            "agenda": agenda,
            "agenda_when": when_at(agenda.occurrence_at, None, series.timezone, user.timezone)
            if agenda is not None and agenda.occurrence_at is not None
            else None,
            "agenda_heading": True,
        },
    )


@router.post("/projects/{project_key}/meeting-series/{series_id}/occurrences/", response_model=None)
async def series_occurrence(
    request: Request, series_id: SeriesId, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Prepare an occurrence (open its meeting, created the first time) or cancel it."""
    series = await _find(db, user, project, series_id, request, Permission.MANAGE_MEETINGS)
    posted = await request.form()
    raw_at = posted.get("occurrence_at")
    action = posted.get("action")
    at = _agenda_at(raw_at if isinstance(raw_at, str) else "")
    if at is None or action not in ("prepare", "cancel"):
        raise ValidationError(_("Choose an occurrence from the list."), field="occurrence_at")
    cancel = action == "cancel"
    try:
        async with db.begin_nested():
            meeting, _created = await _series.materialise(db, project, series, at, user, cancel=cancel)
    except AppError as exc:
        if exc.code not in _ERRORS:
            raise
        return redirect_to(series_path(project.key, series_id) + f"?error={_ERRORS[exc.code]}", 303)
    if cancel:
        return redirect_to(series_path(project.key, series_id) + "?notice=cancelled", 303)
    return redirect_to(f"/projects/{project.key}/meetings/{meeting.number}/", 303)


@router.post("/projects/{project_key}/meeting-series/{series_id}/speakers/{memory_id}/delete/", response_model=None)
async def series_speaker_forget(
    request: Request,
    series_id: SeriesId,
    memory_id: Annotated[int, Path(ge=1, le=MAX_DB_INT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Forget a remembered speaker label of the series."""
    series = await _find(db, user, project, series_id, request, Permission.MANAGE_MEETINGS)
    await forget(db, series, memory_id, user)
    return redirect_to(series_path(project.key, series_id) + "?notice=forgotten#speakers", 303)
