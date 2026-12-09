"""htmx partial of the meeting page: one more page of the transcript, the matches of a search, or given passages.

``GET /projects/{key}/meetings/{n}/transcript/`` answers page ``page`` of the
passages (200 a page) as list items, followed by the "load more" item
when passages remain; ``through`` (a passage number) runs the page on to the
end of the page that holds it, so a link to ``#p640`` loads everything up to
passage 640 without a gap. ``q`` answers the passages whose text contains
it. ``numbers`` (comma separated, at most 20) answers just those passages:
review mode (``frontend/js/modules/transcript-review.js``) redraws what an
edit, a split or a merge changed. Access is the meeting page's: 404 for a
meeting the reader may not open; the review tools are in the rows only for
a reader with ``manage_meetings``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ValidationError
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_pages import REDRAW_LIMIT, TRANSCRIPT_PAGE_SIZE, MeetingPageService
from specivo.services.permission_service import Permission, check_permission
from specivo.web.deps import ProjectForReader, WebUser, get_templates
from specivo.web.meeting_selection import actions_for, markers_context
from specivo.web.meeting_view import passage_rows, plays
from specivo.web.pagination import Paging, fixed_page_params

router = APIRouter(tags=["web-meetings"], include_in_schema=False)
_pages = MeetingPageService()
_PAGING = fixed_page_params(TRANSCRIPT_PAGE_SIZE)


def _numbers(raw: str) -> tuple[int, ...]:
    """The passage numbers of ``numbers=3,17``; 422 for anything else."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) > REDRAW_LIMIT or not all(p.isascii() and p.isdigit() and 0 < int(p) <= MAX_DB_INT for p in parts):
        raise ValidationError(f"numbers: at most {REDRAW_LIMIT} passage numbers, separated by commas")
    return tuple(int(p) for p in parts)


@router.get("/projects/{project_key}/meetings/{number}/transcript/", response_class=HTMLResponse)
async def transcript_partial(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    paging: Paging = Depends(_PAGING),
    through: int | None = Query(None, gt=0, le=MAX_DB_INT),
    q: str = Query("", max_length=200),
    numbers: str = Query("", max_length=400),
) -> Response:
    """Page *paging* of the meeting's passages, or the passages of *numbers* (see the module docstring)."""
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    wanted = _numbers(numbers)
    if wanted:
        page = await _pages.passages(db, meeting, user, wanted)
    else:
        page = await _pages.transcript_page(db, meeting, user, offset=paging.offset, through=through, query=q)
    manage = await check_permission(user, project.id, Permission.MANAGE_MEETINGS, db, request)
    response = get_templates().TemplateResponse(
        request,
        "pages/meetings/_transcript_page.html",
        context={
            "project": project,
            "meeting": meeting,
            "transcript": page,
            "rows": passage_rows(page, meeting.media_offset_ms),
            "has_player": plays(meeting),
            "can_manage": manage,
            "actions": await actions_for(db, request, user, project, manage=manage),
            **await markers_context(db, meeting, user),
            "redraw": bool(wanted),
            "meeting_url": f"/projects/{project.key}/meetings/{meeting.number}/",
            "transcript_url": f"/projects/{project.key}/meetings/{meeting.number}/transcript/",
        },
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
