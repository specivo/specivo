"""A project's timeline page (``/projects/{key}/timeline/``): the Gantt chart and its table.

The server renders the toolbar (grouping, zoom, filters), the table of rows
under the chart, the "Unscheduled" list and the empty and truncated states
from :meth:`TimelineService.build <specivo.services.timeline_service.TimelineService.build>`
for the signed-in reader. The chart itself is drawn in the browser
(``timeline.min.js``, ``frontend/js/modules/timeline.js``) from the timeline
endpoint, whose URL the chart element carries (``data-endpoint``) with the
same grouping and filters, so the table and the chart hold the same rows.

The state lives in the URL (:mod:`specivo.web.timeline_view`). The grouping
links and the filter form work without JavaScript; a form submitted that way
is redirected (303) to the canonical URL of its state, unless the page dropped
a filter and says so. With htmx they are boosted
(:mod:`specivo.web.htmx_body`):
the page body (``#sp-timeline``, named in ``HX-Target``) is answered alone,
swapped in, and the URL pushed (``HX-Push-Url``). A request that names the
table section (``#sp-tl-table-section``) gets that section alone, nothing
pushed: the refresh after a reschedule (``timeline-reschedule.js``). Every
answer is ``private, no-store``.

A filter the page cannot use is dropped with a notice instead of failing: an
assignee the reader may not list (the same for an unknown login), a version
the reader may not read (the same for an unknown one), a window the endpoint
refuses. A project the reader may not read answers 404, the same
as an unknown key; a project with issue tracking off shows the empty state.

Rescheduling (``frontend/js/modules/timeline-drag.js`` and
``timeline-keys.js``): a reader who may edit the project's issues gets the
reschedule preview dialog and the date form dialog on the page, and an "Edit
dates" button on each row they may move. The date form of one issue is
:func:`timeline_date_form`; every change still goes through the preview and
``POST /api/v1/scheduling/apply/``, which check the permissions again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.time_window import TimeWindow, parse_window
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.services.calendar_access import AssigneeFilter, assignee_filter, has_issue_module
from specivo.services.calendar_model import SCOPE_ME
from specivo.services.permission_service import Permission, check_permission
from specivo.services.timeline_layout import GROUPINGS
from specivo.services.timeline_service import (
    NONE,
    Timeline,
    TimelineFilters,
    TimelineService,
    parse_id,
    version_filter,
)
from specivo.services.version_service import VersionService
from specivo.web.deps import PROJECT_NOT_FOUND, WebUser, get_templates, readable_project
from specivo.web.htmx_body import canonical_redirect, finish, wants_body
from specivo.web.pages.issues import person_chip
from specivo.web.timeline_view import (
    STATUS_CHOICES,
    ZOOMS,
    TimelineState,
    followed_predecessors,
    parse_state,
    violated_predecessors,
)

router = APIRouter(tags=["web-timeline"], include_in_schema=False)
_service = TimelineService()

#: The id of the element the page's own htmx requests target (``_body.html``).
BODY_ID = "sp-timeline"
#: The id of the table section (``_table.html``), which the refresh after a reschedule asks for alone.
TABLE_ID = "sp-tl-table-section"
#: A login as the notice may repeat it: login characters only, and short.
_LOGIN_LIKE = re.compile(r"[A-Za-z0-9._@+-]{1,64}")

#: Notices of a dropped filter.
DROPPED_ASSIGNEE = "assignee"
DROPPED_WINDOW = "window"
DROPPED_FILTERS = "filters"


def page_path(key: str) -> str:
    """The timeline page of project *key*."""
    return f"/projects/{key}/timeline/"


@dataclass(slots=True)
class _Read:
    """What the page read: the timeline (None with issue tracking off), the state it used and what it dropped."""

    state: TimelineState
    timeline: Timeline | None = None
    assignee: AssigneeFilter = field(default_factory=AssigneeFilter)
    dropped: list[str] = field(default_factory=list)


async def _assignee(db: AsyncSession, user: User, read: _Read) -> None:
    """Resolve the assignee filter (``none`` as it is); drop one that names nobody the reader may list."""
    text = read.state.assignee
    if not text or text.lower() == NONE:
        read.state = replace(read.state, assignee=text.lower())
        return
    read.assignee = await assignee_filter(db, user, text)
    if read.assignee.unknown:
        read.dropped.append(DROPPED_ASSIGNEE)
    read.state = replace(read.state, assignee=read.assignee.text)


async def _version(db: AsyncSession, user: User, project: Project, read: _Read) -> None:
    """Drop a version filter naming no version the reader may see (the endpoint's 404), with the filters notice.

    The URL state holds only ids and ``none`` (:func:`~specivo.web.timeline_view.parse_state`), so the filter's
    422 for another value cannot happen here.
    """
    if not read.state.version:
        return
    try:
        await version_filter(db, user, project, read.state.version)
    except NotFoundError:
        read.dropped.append(DROPPED_FILTERS)
        read.state = replace(read.state, version="")


def _window(user: User, read: _Read) -> TimeWindow:
    """The window of the state; a refused one is dropped (the default window instead)."""
    try:
        return parse_window(read.state.since or None, read.state.until or None, tz=user.timezone, allow_as_of=False)
    except ValidationError:
        read.dropped.append(DROPPED_WINDOW)
        read.state = replace(read.state, since="", until="")
        return TimeWindow()


def _filters(state: TimelineState, window: TimeWindow) -> TimelineFilters:
    return TimelineFilters(
        window=window,
        version=state.version or None,
        sprint=state.sprint or None,
        assignee=state.assignee or None,
        status=state.status or None,
    )


async def _build(db: AsyncSession, user: User, project: Project, read: _Read, window: TimeWindow) -> Timeline:
    """The service's timeline; a refused filter set is dropped (no filters), a refused reader is the uniform 404."""
    try:
        try:
            return await _service.build(db, user, project.key, _filters(read.state, window), read.state.group)
        except ValidationError:
            # A window outside the years the endpoint takes: no filters.
            read.dropped.append(DROPPED_FILTERS)
            read.state = TimelineState(group=read.state.group, zoom=read.state.zoom)
            return await _service.build(db, user, project.key, None, read.state.group)
    except NotFoundError as exc:
        if exc.field == "version":
            # The version went away since _version checked it: drop it like an unknown one.
            read.dropped.append(DROPPED_FILTERS)
            read.state = replace(read.state, version="")
            return await _build(db, user, project, read, window)
        raise HTTPException(status_code=404, detail=PROJECT_NOT_FOUND) from None


async def _can_reschedule(db: AsyncSession, user: User, project: Project, read: _Read) -> bool:
    """Whether the page offers rescheduling: issue tracking on and ``edit_issues`` in the project.

    Each row says whether it may be moved (``editable``); this decides only
    whether the dialogs are on the page, so rows a filter brings in later work.
    """
    return read.timeline is not None and await check_permission(user, project.id, Permission.EDIT_ISSUES, db)


async def _read(db: AsyncSession, user: User, project: Project, state: TimelineState) -> _Read:
    """The timeline for *state*, dropping what the endpoint would refuse (see the module docstring)."""
    read = _Read(state)
    if not await has_issue_module(db, project.id):
        # The empty state, for the readers who may read the project's issues; the uniform 404 for the others.
        if not await check_permission(user, project.id, Permission.VIEW_ISSUES, db):
            raise HTTPException(status_code=404, detail=PROJECT_NOT_FOUND)
        return read
    await _assignee(db, user, read)
    await _version(db, user, project, read)
    read.timeline = await _build(db, user, project, read, _window(user, read))
    return read


def _echoable(login: str | None) -> str:
    """*login* if it looks like a login, to repeat in the notice; else "" (the notice then names no one).

    Keeps a crafted address from putting arbitrary sentences into a notice of the page.
    """
    return login if login and _LOGIN_LIKE.fullmatch(login) else ""


def _canonical_redirect(request: Request, read: _Read, path: str) -> Response | None:
    """Without htmx, send a URL that names the state in another form (a plain form submit) to its canonical form.

    So reloading and sharing give the same address as the links do. Not when the page dropped a filter: its
    notice says what was dropped (and, for an assignee, what was typed), which the canonical URL would lose.
    Such a submit reads the timeline twice (here, to learn what was dropped, and after the redirect): only
    the no-JavaScript path pays for it.
    """
    if read.dropped:
        return None
    return canonical_redirect(request, read.state.pairs(), read.state.url(path))


async def _version_label(db: AsyncSession, user: User, project: Project, value: str) -> str:
    if value == NONE:
        return _("No version")
    version_id = parse_id(value)
    version = await VersionService().get_visible(db, project, user, version_id) if version_id else None
    return version.name if version else _("Unknown version")


async def _sprint_label(db: AsyncSession, project: Project, value: str) -> str:
    if value == NONE:
        return _("No sprint")
    sprint_id = parse_id(value)
    stmt = select(Sprint.name).where(Sprint.id == sprint_id, Sprint.project_id == project.id)
    name = await db.scalar(stmt) if sprint_id else None
    return name or _("Unknown sprint")


def _assignee_chip(read: _Read) -> dict[str, Any] | None:
    if not read.state.assignee:
        # No assignee filter applied (none asked for, or the filters were dropped).
        return None
    if read.state.assignee == NONE:
        return {"label": _("Unassigned")}
    if read.assignee.person is None:
        return None
    return person_chip(read.assignee.person, _("Me") if read.state.assignee == SCOPE_ME else None)


async def _chips(db: AsyncSession, user: User, project: Project, read: _Read) -> dict[str, dict[str, Any]]:
    """Server-rendered labels of the version, sprint and assignee filters (a hidden one gets a generic label)."""
    state = read.state
    chips: dict[str, dict[str, Any]] = {}
    if state.version:
        chips["version"] = {"label": await _version_label(db, user, project, state.version)}
    if state.sprint:
        chips["sprint"] = {"label": await _sprint_label(db, project, state.sprint)}
    assignee = _assignee_chip(read)
    if assignee is not None:
        chips["assignee"] = assignee
    for name, chip in chips.items():
        chip["value"] = getattr(state, name)
        chip["clear_url"] = state.url(page_path(project.key), **{name: ""})
    return chips


def _context(
    user: User, project: Project, read: _Read, chips: dict[str, dict[str, Any]], can_reschedule: bool
) -> dict[str, Any]:
    timeline, state, path = read.timeline, read.state, page_path(project.key)
    return {
        "can_reschedule": can_reschedule,
        "dates_path": f"{path}dates/",
        "user": user,
        "project": project,
        "state": state,
        "timeline": timeline,
        "page_path": path,
        "data_url": state.api_url(project.key),
        "groupings": GROUPINGS,
        "zooms": ZOOMS,
        "status_choices": STATUS_CHOICES,
        "chips": chips,
        "dropped": read.dropped,
        "unknown_assignee": _echoable(read.assignee.unknown),
        "violated": violated_predecessors(timeline.dependencies) if timeline else {},
        "follows": followed_predecessors(timeline.dependencies) if timeline else {},
        "module_off": timeline is None,
        "active_page": "project_timeline",
        "active_project": project,
    }


@router.get("/projects/{key}/timeline/", response_class=HTMLResponse)
async def project_timeline(
    request: Request,
    key: str,
    user: WebUser,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """A project's timeline: its dated issues as bars and milestones on a time axis, and the same rows as a table."""
    project = await readable_project(db, user, key)
    read = await _read(db, user, project, parse_state(request.query_params))
    path = page_path(project.key)
    redirect = _canonical_redirect(request, read, path)
    if redirect is not None:
        return redirect
    table_only = wants_body(request, TABLE_ID)
    # The table alone shows no filter chips: skip their label queries.
    chips = {} if table_only else await _chips(db, user, project, read)
    context = _context(user, project, read, chips, await _can_reschedule(db, user, project, read))
    templates = get_templates()
    if table_only:
        return finish(templates.TemplateResponse(request, "pages/timeline/_table_only.html", context=context))
    body_only = wants_body(request, BODY_ID)
    template = "pages/timeline/_body.html" if body_only else "pages/timeline/index.html"
    response = templates.TemplateResponse(request, template, context=context)
    return finish(response, read.state.url(path) if body_only else None)


@router.get("/projects/{key}/timeline/dates/{ref}/", response_class=HTMLResponse)
async def timeline_date_form(
    request: Request,
    key: str,
    ref: str,
    user: WebUser,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The date form of one issue of the timeline (``pages/timeline/_date_form.html``), read afresh.

    200 with the form and the issue's ``lock_version`` when the reader may
    move it; 403 with the reason (closed, a parent, no right to edit) when not;
    404 for an issue that is not one of this project's issues the reader may
    see, and for a project the reader may not read. Submitting it opens the
    reschedule preview: nothing is written here.
    """
    project = await readable_project(db, user, key)
    try:
        row = await _service.row(db, user, project.key, ref)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Not found") from None
    response = get_templates().TemplateResponse(
        request,
        "pages/timeline/_date_form.html",
        context={"user": user, "project": project, "row": row},
        status_code=200 if row.editable else 403,
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
