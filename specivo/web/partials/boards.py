"""Board fragments: the content of the project board and the sprint board, for a live refresh.

The ``liveBoard`` component fetches these after an issue event on the
project topic and swaps them into the page. Each takes the same query string
as its page (filters, ``board_per_col``) plus the lane pages on screen
(``lanes=<status id>:<page>,...``), loads the board
the same way and applies the same permission checks, so a fragment is what a
reload would show this reader. ``changed=<issue ids>`` (at most
:data:`specivo.web.boards.MAX_CHANGED_IDS`) asks for the "changed" chip on
those cards; an id the reader cannot see on this board gets nothing.

The lane endpoints (``.../board/lanes/<status id>/?page=N`` with the board's
filters) render one lane on one page: htmx swaps it in place of the lane, so
paging a lane never changes the page URL. Without htmx they answer a page of
their own holding that lane, the pager's fallback without JavaScript.

A visitor without a session is sent to the login page, as every partial is;
a project or sprint the reader cannot reach is a 404, and so is a status that
does not exist.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.lookup_cache import get_lookups
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.issue_service import IssueService
from specivo.web.boards import (
    IssueListQuery,
    board_context,
    board_moves,
    change_chips,
    live_query,
    parse_changed_ids,
    parse_lane_pages,
    project_board_empty,
    project_lane_path,
    sprint_lane_path,
)
from specivo.web.deps import ProjectForReader, WebUser, get_templates
from specivo.web.pages.sprints import SPRINT_BOARD_SORT, load_sprint_board, sprint_for_board

router = APIRouter(prefix="/partials/projects", tags=["web-partials"], include_in_schema=False)

_issue_svc = IssueService()

#: A fragment reflects the moment it was asked for; never reuse one.
_NO_STORE = {"Cache-Control": "no-store"}


def _issue_list_query(
    status: str,
    tracker_id: str,
    assigned_to_id: str,
    priority_id: str,
    tag_id: str,
    fixed_version_id: str,
    sort: str,
    board_per_col: int,
) -> IssueListQuery:
    return IssueListQuery(
        status=status,
        tracker_id=tracker_id,
        assigned_to_id=assigned_to_id,
        priority_id=priority_id,
        tag_id=tag_id,
        fixed_version_id=fixed_version_id,
        sort=sort,
        view="board",
        board_per_col=board_per_col,
    )


async def _status(db: AsyncSession, status_id: int) -> IssueStatus:
    status = await db.get(IssueStatus, status_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Status not found")
    return status


def _render_lane(request: Request, user: User, project: Project, context: dict, board_url: str, title: str) -> Response:
    """One lane: the bare lane for htmx, else a page of its own (the pager without JavaScript)."""
    templates = get_templates()
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(request, "pages/issues/_board_lane.html", context=context, headers=_NO_STORE)
    page_context = {
        **context,
        "user": user,
        "project": project,
        "active_project": project,
        "board_url": board_url,
        "board_title": title,
    }
    return templates.TemplateResponse(request, "pages/issues/board_lane.html", context=page_context, headers=_NO_STORE)


@router.get("/{project_key}/issues/board/", response_class=HTMLResponse)
async def project_board_fragment(  # noqa: PLR0913
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    status: str = Query("open"),
    tracker_id: str = Query(""),
    assigned_to_id: str = Query(""),
    priority_id: str = Query(""),
    tag_id: str = Query(""),
    fixed_version_id: str = Query(""),
    sort: str = Query("created_at:desc"),
    board_per_col: int = Query(10, ge=5, le=50),
    changed: str = Query(""),
    lanes: str = Query(""),
) -> Response:
    """The board view of the issue list for the page's query string, each lane on its page (``lanes``)."""
    query = _issue_list_query(
        status, tracker_id, assigned_to_id, priority_id, tag_id, fixed_version_id, sort, board_per_col
    )
    board_lanes = await _issue_svc.board_lanes(
        db, project.id, query.filters(user), sort, user, per_lane=board_per_col, lane_pages=parse_lane_pages(lanes)
    )
    statuses = (await get_lookups(db)).statuses
    changed_ids = parse_changed_ids(changed)
    shown = [issue for cards in board_lanes.cards.values() for issue in cards]
    chips = await change_chips(db, user, project.id, shown, changed_ids, statuses) if changed_ids else None
    context = {
        "user": user,
        "project": project,
        "board_fragment": True,
        **board_context(
            lanes=board_lanes,
            statuses=statuses,
            board_per_col=board_per_col,
            lane_path=project_lane_path(project.key),
            query=live_query(request.query_params),
            chips=chips,
            moves=await board_moves(db, user, project.id, board_lanes),
        ),
        **project_board_empty(user.is_anonymous),
    }
    return get_templates().TemplateResponse(request, "pages/issues/_board.html", context=context, headers=_NO_STORE)


@router.get("/{project_key}/issues/board/lanes/{status_id}/", response_class=HTMLResponse)
async def project_board_lane(  # noqa: PLR0913
    status_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    status: str = Query("open"),
    tracker_id: str = Query(""),
    assigned_to_id: str = Query(""),
    priority_id: str = Query(""),
    tag_id: str = Query(""),
    fixed_version_id: str = Query(""),
    sort: str = Query("created_at:desc"),
    board_per_col: int = Query(10, ge=5, le=50),
    page: int = Query(1, ge=1, le=100_000),
) -> Response:
    """One lane of the project board on *page*, with the board's filters: what its pager swaps in."""
    lane_status = await _status(db, status_id)
    query = _issue_list_query(
        status, tracker_id, assigned_to_id, priority_id, tag_id, fixed_version_id, sort, board_per_col
    )
    board_lanes = await _issue_svc.board_lanes(
        db,
        project.id,
        query.filters(user),
        sort,
        user,
        per_lane=board_per_col,
        lane_pages={status_id: page},
        where=[Issue.status_id == status_id],
    )
    board_query = live_query(request.query_params)
    context = {
        "lane_status": lane_status,
        **board_context(
            lanes=board_lanes,
            statuses=[lane_status],
            board_per_col=board_per_col,
            lane_path=project_lane_path(project.key),
            query=board_query,
            moves=await board_moves(db, user, project.id, board_lanes),
        ),
    }
    back_query = urlencode([(k, v) for k, v in parse_qsl(board_query, keep_blank_values=True) if k != "view"])
    board_url = f"/projects/{project.key}/issues/?" + "&".join(q for q in (back_query, "view=board") if q)
    return _render_lane(request, user, project, context, board_url, project.name)


@router.get("/{project_key}/sprints/{sprint_id}/board/", response_class=HTMLResponse)
async def sprint_board_fragment(
    sprint_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    board_per_col: int = Query(10, ge=1, le=50),
    changed: str = Query(""),
    lanes: str = Query(""),
) -> Response:
    """The sprint board for the page's query string, each lane on its page (``lanes``)."""
    _sprint, board = await load_sprint_board(
        db, request, project, user, sprint_id, board_per_col, parse_changed_ids(changed), parse_lane_pages(lanes)
    )
    context = {"user": user, "project": project, "board_fragment": True, **board}
    return get_templates().TemplateResponse(request, "pages/issues/_board.html", context=context, headers=_NO_STORE)


@router.get("/{project_key}/sprints/{sprint_id}/board/lanes/{status_id}/", response_class=HTMLResponse)
async def sprint_board_lane(
    sprint_id: int,
    status_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    board_per_col: int = Query(10, ge=1, le=50),
    page: int = Query(1, ge=1, le=100_000),
) -> Response:
    """One lane of the sprint board on *page*: what its pager swaps in."""
    sprint = await sprint_for_board(db, project, sprint_id)
    lane_status = await _status(db, status_id)
    board_lanes = await _issue_svc.board_lanes(
        db,
        None,
        {"status": "all"},
        SPRINT_BOARD_SORT,
        user,
        per_lane=board_per_col,
        lane_pages={status_id: page},
        where=[Issue.sprint_id == sprint.id, Issue.status_id == status_id],
    )
    board_query = live_query(request.query_params)
    context = {
        "lane_status": lane_status,
        **board_context(
            lanes=board_lanes,
            statuses=[lane_status],
            board_per_col=board_per_col,
            lane_path=sprint_lane_path(project.key, sprint.id),
            query=board_query,
            moves=await board_moves(db, user, project.id, board_lanes),
        ),
    }
    board_url = f"/projects/{project.key}/sprints/{sprint.id}/board/" + (f"?{board_query}" if board_query else "")
    return _render_lane(request, user, project, context, board_url, sprint.name)
