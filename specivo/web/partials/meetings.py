"""htmx partial of the meeting page: one more page of the transcript, or the matches of a search.

``GET /projects/{key}/meetings/{n}/transcript/`` answers the passages from
``offset`` (200 at a time) as list items, followed by the "load more" item
when passages remain; ``through`` (a passage number) runs the page on to the
end of the page that holds it, so a link to ``#p640`` loads everything up to
passage 640 without a gap. ``q`` answers the passages whose text contains
it. Access is the meeting page's: 404 for a meeting the reader may not open.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.services.meeting_lookup import find_meeting
from specivo.services.meeting_pages import MeetingPageService
from specivo.web.deps import ProjectForReader, WebUser, get_templates
from specivo.web.meeting_form import MAX_DB_INT
from specivo.web.meeting_view import passage_rows, plays

router = APIRouter(tags=["web-meetings"], include_in_schema=False)
_pages = MeetingPageService()


@router.get("/projects/{project_key}/meetings/{number}/transcript/", response_class=HTMLResponse)
async def transcript_partial(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    offset: int = Query(0, ge=0, le=1_000_000),
    through: int | None = Query(None, gt=0, le=MAX_DB_INT),
    q: str = Query("", max_length=200),
) -> Response:
    """Passages of the meeting from *offset* (see the module docstring)."""
    project, meeting = await find_meeting(db, project.key, number, user, request=request)
    page = await _pages.transcript_page(db, meeting, user, offset=offset, through=through, query=q)
    response = get_templates().TemplateResponse(
        request,
        "pages/meetings/_transcript_page.html",
        context={
            "project": project,
            "meeting": meeting,
            "transcript": page,
            "rows": passage_rows(page, meeting.media_offset_ms),
            "has_player": plays(meeting),
            "meeting_url": f"/projects/{project.key}/meetings/{meeting.number}/",
            "transcript_url": f"/projects/{project.key}/meetings/{meeting.number}/transcript/",
        },
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response
