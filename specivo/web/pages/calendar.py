"""Calendar pages: My calendar (``/calendar/``) and a project's calendar (``/projects/{key}/calendar/``).

Both render :meth:`CalendarService.items <specivo.services.calendar_service.CalendarService.items>`
for the signed-in reader: scope ``me``, or ``project:KEY`` with an optional
assignee. The state lives in the URL (:mod:`specivo.web.calendar_view`).

Navigation (previous, next, today, "Load more", the filters) is plain links
and a GET form, so the page works without JavaScript; a form submitted that
way is redirected (303) to the canonical URL of its state. With htmx they are
boosted: the calendar body (``#sp-calendar``, named in ``HX-Target``) is
answered alone, swapped in, and the URL pushed (``HX-Push-Url``, the canonical
form of the state). The grids' day popover ("+N more") asks the same URL with
the day as ``date`` and ``HX-Target: sp-cal-pop-body``, and gets the selected
day's list alone (``_daylist.html``), so the page never carries a copy of each
day's items. Every answer is ``private, no-store``.

A project the reader may not read answers 404, the same as an unknown key,
before the assignee filter is looked up; a project with issue tracking off
shows the empty state. Signed-out visitors go to the login page.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import prefixed
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import get_locale, recipient_timezone
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.calendar_access import (
    AssigneeFilter,
    assignee_filter,
    has_issue_module,
    project_scope,
)
from specivo.services.calendar_model import SCOPE_ME, CalendarResult, CalendarScope, ResolvedScope
from specivo.services.calendar_service import CalendarService, default_kinds
from specivo.services.week_start import first_weekday
from specivo.web.calendar_grid import build_month, build_week, hour_labels, wanted_kinds, weekday_names
from specivo.web.calendar_view import (
    FILTER_KINDS,
    GRID_MAX_ITEMS,
    GRID_VIEWS,
    READY_VIEWS,
    STEP_DAYS,
    VIEW_MONTH,
    VIEWS,
    CalendarState,
    Period,
    agenda_days,
    pager_links,
    parse_state,
    period_of,
)
from specivo.web.deps import PROJECT_NOT_FOUND, WebUser, get_templates, readable_project, redirect_to

router = APIRouter(tags=["web-calendar"], include_in_schema=False)
_service = CalendarService()
_grid_service = CalendarService(limit=GRID_MAX_ITEMS)

MY_PATH = "/calendar/"


def project_path(key: str) -> str:
    """The calendar page of project *key*."""
    return f"/projects/{key}/calendar/"


def _state(request: Request, *, project: bool) -> CalendarState:
    params = request.query_params
    return parse_state(
        view=params.get("view", ""),
        start=params.get("date", ""),
        days=params.get("days", ""),
        kinds=params.getlist("kinds"),
        # Without JavaScript the assignee field submits what was typed under ``assignee_text``.
        assignee=params.get("assignee", "") or params.get("assignee_text", ""),
        project=project,
    )


@dataclass(frozen=True, slots=True)
class _Where:
    """Which calendar: a project's, or the reader's own (``project`` None)."""

    project: Project | None

    @property
    def path(self) -> str:
        return project_path(self.project.key) if self.project is not None else MY_PATH

    @property
    def scope(self) -> str:
        return f"project:{self.project.key}" if self.project is not None else SCOPE_ME

    def nav(self) -> dict[str, object]:
        """The sidebar entry to mark (and the project whose navigation shows)."""
        if self.project is None:
            return {"active_page": "calendar"}
        return {"active_page": "project_calendar", "active_project": self.project}


#: The id of the element the calendar's own htmx requests target (``_body.html``).
BODY_ID = "sp-calendar"
#: The id of the grids' day popover body (``_month.html``, ``_week.html``): its request gets the day list alone.
POPOVER_ID = "sp-cal-pop-body"
#: What answers the popover: the selected day's list alone.
DAYLIST_TEMPLATE = "pages/calendar/_daylist.html"
#: Every answer: the agenda lists private titles, so no shared cache keeps it; the body and the page differ.
_HEADERS = {"Cache-Control": "private, no-store", "Vary": "HX-Request, HX-Target, HX-History-Restore-Request"}


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _wants_body(request: Request) -> bool:
    """An htmx navigation inside the page (it targets the calendar body): answer the body alone."""
    headers = request.headers
    return _is_htmx(request) and headers.get("HX-Target") == BODY_ID and not headers.get("HX-History-Restore-Request")


def _template(request: Request, state: CalendarState) -> str:
    """The template that answers: the whole page, the body (a navigation), or a grid's day list (its popover)."""
    if _is_htmx(request) and state.view in GRID_VIEWS and request.headers.get("HX-Target") == POPOVER_ID:
        return DAYLIST_TEMPLATE
    return "pages/calendar/_body.html" if _wants_body(request) else "pages/calendar/index.html"


def _canonical_redirect(request: Request, state: CalendarState, path: str, unknown_assignee: str) -> Response | None:
    """Without htmx, send a URL that names the state in another form (a plain form submit) to its canonical form.

    So reloading and sharing give the same address as the links do. Not when the assignee named nobody: the
    page says so, with what was typed.
    """
    if _is_htmx(request) or unknown_assignee:
        return None
    asked = parse_qsl(request.url.query, keep_blank_values=True)
    if asked == state.pairs():
        return None
    return redirect_to(state.url(path), status_code=303)


def _kinds(state: CalendarState) -> tuple[str, ...] | None:
    """The kinds to read: the filter's (the service's defaults when none); the grids add issue spans."""
    if state.view not in GRID_VIEWS:
        return state.kinds or None
    return wanted_kinds(state.kinds or sorted(default_kinds()))


def _view_context(user: User, state: CalendarState, period: Period, result: CalendarResult) -> dict[str, object]:
    """What the chosen view's template needs, and how many days have items (the screen reader's summary)."""
    if state.view not in GRID_VIEWS:
        days = agenda_days(result)
        return {"days": days, "busy_days": len(days)}
    zone = recipient_timezone(user.timezone)
    weekday = first_weekday(user)
    out: dict[str, object] = {"weekdays": weekday_names(weekday, get_locale())}
    if state.view == VIEW_MONTH:
        rows = build_month(result.items, zone, period.selected, weekday)
        out["month_rows"] = rows
        cells = [cell for row in rows for cell in row.days]
    else:
        week = build_week(result.items, zone, period.selected, weekday)
        out["week"] = week
        out["hour_labels"] = hour_labels(week.hours, get_locale())
        cells = week.row.days
    out["selected_day"] = next((cell for cell in cells if cell.day == period.selected), None)
    out["busy_days"] = sum(1 for cell in cells if cell.items)
    return out


async def _resolved(db: AsyncSession, user: User, where: _Where) -> ResolvedScope:
    """The calendar's scope, if *user* may read it (``view_issues`` in a project); else the page's 404."""
    if where.project is None:
        return ResolvedScope(CalendarScope(SCOPE_ME), subject=user)
    try:
        return await project_scope(db, user, where.project)
    except NotFoundError:
        raise HTTPException(status_code=404, detail=PROJECT_NOT_FOUND) from None


async def _read(
    db: AsyncSession, user: User, scope: ResolvedScope, state: CalendarState, period: Period, picked: AssigneeFilter
) -> CalendarResult:
    """The items of *state*'s period; none at all when every kind was unticked."""
    window = period.window(user.timezone)
    if state.no_kinds:
        return CalendarService.nothing(user, scope, window)
    service = _grid_service if state.view in GRID_VIEWS else _service
    return await service.items(db, user, scope, window, _kinds(state), assignee=picked.person)


async def _render(request: Request, db: AsyncSession, user: User, where: _Where) -> Response:
    state = _state(request, project=where.project is not None)
    # Access first: a reader without view_issues gets the 404 before any assignee lookup runs.
    scope = await _resolved(db, user, where)
    picked = await assignee_filter(db, user, state.assignee, project=where.project)
    state = replace(state, assignee=picked.text)
    period = period_of(state, user.timezone, first_weekday(user))
    result = await _read(db, user, scope, state, period, picked)
    redirect = _canonical_redirect(request, state, where.path, picked.unknown)
    if redirect is not None:
        return redirect
    context = {
        "user": user,
        "project": where.project,
        "state": state,
        "period": period,
        "result": result,
        **_view_context(user, state, period, result),
        "links": pager_links(state, period, where.path),
        "page_path": where.path,
        "views": [(view, view in READY_VIEWS) for view in VIEWS],
        "filter_kinds": FILTER_KINDS,
        "step_days": STEP_DAYS,
        "assignee_person": picked.person,
        "unknown_assignee": picked.unknown,
        "module_off": where.project is not None and not await has_issue_module(db, where.project.id),
        **where.nav(),
    }
    template = _template(request, state)
    context["popover"] = template == DAYLIST_TEMPLATE
    response = get_templates().TemplateResponse(request, template, context=context)
    response.headers.update(_HEADERS)
    if template.endswith("_body.html"):
        response.headers["HX-Push-Url"] = prefixed(state.url(where.path))
    return response


@router.get(MY_PATH, response_class=HTMLResponse)
async def my_calendar(request: Request, user: WebUser, db: AsyncSession = DB_SESSION) -> Response:
    """My calendar: the reader's scheduled items, by day, with their overdue issues first."""
    return await _render(request, db, user, _Where(None))


@router.get("/projects/{key}/calendar/", response_class=HTMLResponse)
async def project_calendar(
    request: Request,
    key: str,
    user: WebUser,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """A project's calendar: its dated issues, versions, sprints and recurring tasks, by day."""
    project = await readable_project(db, user, key)
    return await _render(request, db, user, _Where(project))
