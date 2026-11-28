"""Board fragments: the content of the project board and the sprint board, for a live refresh.

The ``liveBoard`` component fetches these after an issue event on the
project topic and swaps them into the page. Each takes the same query string
as its page (filters, ``board_per_col``, per-column offsets), loads the board
the same way and applies the same permission checks, so a fragment is what a
reload would show this reader. ``changed=<issue ids>`` (at most
:data:`specivo.web.boards.MAX_CHANGED_IDS`) asks for the "changed" chip on
those cards; an id the reader cannot see on this board gets nothing.

A visitor without a session is sent to the login page, as every partial is;
a project or sprint the reader cannot reach is a 404.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.lookup_cache import get_lookups
from specivo.services.issue_service import IssueService
from specivo.web.boards import (
    PROJECT_BOARD_LIMIT,
    IssueListQuery,
    board_context,
    change_chips,
    parse_changed_ids,
    project_board_empty,
)
from specivo.web.deps import ProjectForReader, WebUser, get_templates
from specivo.web.pages.sprints import load_sprint_board

router = APIRouter(prefix="/partials/projects", tags=["web-partials"], include_in_schema=False)

_issue_svc = IssueService()

#: A fragment reflects the moment it was asked for; never reuse one.
_NO_STORE = {"Cache-Control": "no-store"}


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
) -> Response:
    """The board view of the issue list for the page's query string."""
    query = IssueListQuery(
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
    issues, total = await _issue_svc.list_issues(
        db,
        project_id=project.id,
        filters=query.filters(user),
        sort=sort,
        offset=0,
        limit=PROJECT_BOARD_LIMIT,
        user=user,
    )
    statuses = (await get_lookups(db)).statuses
    changed_ids = parse_changed_ids(changed)
    chips = await change_chips(db, user, project.id, issues, changed_ids, statuses) if changed_ids else None
    context = {
        "user": user,
        "project": project,
        "board_fragment": True,
        **board_context(
            issues=issues,
            statuses=statuses,
            total=total,
            board_per_col=board_per_col,
            query_params=request.query_params,
            chips=chips,
        ),
        **project_board_empty(user.is_anonymous),
    }
    return get_templates().TemplateResponse(request, "pages/issues/_board.html", context=context, headers=_NO_STORE)


@router.get("/{project_key}/sprints/{sprint_id}/board/", response_class=HTMLResponse)
async def sprint_board_fragment(
    sprint_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    board_per_col: int = Query(10, ge=1, le=50),
    changed: str = Query(""),
) -> Response:
    """The sprint board for the page's query string."""
    _sprint, board = await load_sprint_board(
        db, request, project, user, sprint_id, board_per_col, parse_changed_ids(changed)
    )
    context = {"user": user, "project": project, "board_fragment": True, **board}
    return get_templates().TemplateResponse(request, "pages/issues/_board.html", context=context, headers=_NO_STORE)
