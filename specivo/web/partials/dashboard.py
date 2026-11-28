"""Htmx partials for the dashboard — return HTML fragments, not full pages.

Each partial renders one block of the dashboard with the same data as the
page (``specivo.web.pages.dashboard``), so a switch or a pager swaps just that
block. Without JavaScript the switches are plain links to the page.
"""

from __future__ import annotations

import datetime
from typing import cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.services import dashboard_service as dash
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect
from specivo.web.pages.dashboard import MY_ISSUES_PAGING, _label_projects, activity_context, spend_context
from specivo.web.pagination import Paging, clamp_to_last

router = APIRouter(prefix="/partials/dashboard", tags=["web-partials"], include_in_schema=False)


@router.get("/my-issues/", response_class=HTMLResponse)
async def my_issues_partial(
    request: Request,
    db: AsyncSession = DB_SESSION,
    paging: Paging = Depends(MY_ISSUES_PAGING),
) -> Response:
    """Return My Open Issues table as an HTML fragment for htmx swapping."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)

    today = datetime.date.today()
    scope = await dash.load_scope(db, user)
    my_issues, total = await dash.my_open_issues(db, scope, offset=paging.offset, limit=paging.limit)
    if paging.past_end(total):
        paging = clamp_to_last(paging, total)
        my_issues, total = await dash.my_open_issues(db, scope, offset=paging.offset, limit=paging.limit)
    _label_projects(scope, my_issues)
    return get_templates().TemplateResponse(
        request,
        "pages/_my_issues.html",
        context={
            "user": user,
            "my_issues": my_issues,
            "my_issues_total": total,
            "my_issues_paging": paging,
            "issue_flags": await dash.issue_flags(db, scope, my_issues, today),
        },
    )


@router.get("/spend/", response_class=HTMLResponse)
async def spend_partial(
    request: Request,
    db: AsyncSession = DB_SESSION,
    period: str = Query("month"),
) -> Response:
    """The AI spend and agent time block for *period* (``today``, ``7d``, ``month``)."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    scope = await dash.load_scope(db, user)
    context = {"user": user, **await spend_context(db, scope, period, utcnow().date())}
    if context["spend"] is None:
        # Neither an administrator nor a manager of AI spend in any project.
        return Response(status_code=403)
    return get_templates().TemplateResponse(request, "pages/dashboard/_spend.html", context=context)


@router.get("/activity/", response_class=HTMLResponse)
async def activity_partial(
    request: Request,
    db: AsyncSession = DB_SESSION,
    who: str = Query("all"),
    actor: str = Query("", max_length=100),
) -> Response:
    """The grouped activity block for *who* (``all``, ``agents``, ``people``), of one login when *actor* is given."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    scope = await dash.load_scope(db, user)
    context = {"user": user, **await activity_context(db, scope, who, actor)}
    return get_templates().TemplateResponse(request, "pages/dashboard/_activity.html", context=context)
