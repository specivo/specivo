"""Partial of the reschedule preview dialog: the plan of a date change as HTML.

The dialog module (``frontend/js/modules/reschedule-preview.js``) posts the
same body as ``POST /api/v1/scheduling/preview/`` here and shows the HTML it
gets back; applying goes through ``POST /api/v1/scheduling/apply/`` with the
``plan_token`` this fragment carries. Both previews count against one rate
limit per user (``schedule_preview``). Errors (404, 403, 422, 429) are the API's JSON
errors; a visitor without a session is sent to the login page, as by every
other web route.
"""

from __future__ import annotations

from typing import cast

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse

from specivo.api.v1.scheduling import PREVIEW_RATE_LIMIT, limit_per_user
from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.schemas.scheduling import SchedulePreviewIn
from specivo.services import scheduling_requests
from specivo.services.scheduling_requests import RequestedChange
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect
from specivo.web.issue_schedule import plan_view

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)


@router.post("/scheduling/preview/", response_class=HTMLResponse)
async def reschedule_preview_partial(
    data: SchedulePreviewIn, request: Request, response: Response, db: DbSession
) -> Response:
    """The plan of the requested date changes as the dialog's body; nothing is written."""
    user = cast("User | None", await get_current_user_optional(request, db))
    if user is None or user.is_anonymous:
        return login_redirect(request)
    await limit_per_user(request, response, user, PREVIEW_RATE_LIMIT)
    requested = [RequestedChange(c.issue, c.start_date, c.due_date) for c in data.changes]
    plan = await scheduling_requests.preview(db, user, requested, data.mode)
    out = await scheduling_requests.plan_out(db, plan, applied=False)
    keys = {m.issue for m in out.moves if m.because == "requested"}
    return get_templates().TemplateResponse(
        request,
        "pages/_reschedule_preview_plan.html",
        context={"user": user, **plan_view(out, keys)},
    )
