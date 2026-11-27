"""HTML fragments of the notification inbox: the bell's popup list and one page of the inbox list.

Both are server-rendered from the same service calls as the REST API
(``specivo.api.v1.notifications``), in the reader's language and timezone,
and share one item macro (``pages/notifications/_item.html``) in a compact
and a full variant. They carry no inline styles or scripts; the bell and the
inbox page components wire the controls through ``data-*`` attributes.

A visitor without a session is sent to the login page, as every partial does.
"""

from __future__ import annotations

from typing import cast
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.notification_render import NotificationView
from specivo.services.notification_service import NotificationService
from specivo.services.notification_store import DEFAULT_LIMIT, MAX_LIMIT
from specivo.web.deps import get_current_user_optional, get_templates, login_redirect

router = APIRouter(prefix="/partials/notifications", tags=["web-partials"], include_in_schema=False)

_notification_service = NotificationService()


async def actor_users(db: AsyncSession, views: list[NotificationView]) -> dict[int, User]:
    """The actors the items name, by id, for their avatars.

    Only actors the reader may list carry an id in a rendered item, so only
    those are loaded.
    """
    ids = {a.id for v in views for a in v.actors if a.id is not None}
    if not ids:
        return {}
    return {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars()}


def list_query(
    *,
    state: str,
    kinds: list[str],
    project_key: str | None,
    issue_ref: str | None,
    limit: int,
    cursor: str | None = None,
) -> str:
    """The list's query string, so the "load more" control keeps the filters."""
    params: list[tuple[str, str]] = [("state", state)]
    params.extend(("kind", k) for k in kinds)
    if project_key:
        params.append(("project_key", project_key))
    if issue_ref:
        params.append(("issue_ref", issue_ref))
    if limit != DEFAULT_LIMIT:
        params.append(("limit", str(limit)))
    if cursor:
        params.append(("cursor", cursor))
    return urlencode(params)


@router.get("/popup/", response_class=HTMLResponse)
async def notification_popup(request: Request, db: AsyncSession = DB_SESSION) -> Response:
    """The bell's popup list: the 8 newest inbox items, unread first, and the footer link."""
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    items = await _notification_service.popup_items(db, user)
    return get_templates().TemplateResponse(
        request,
        "pages/notifications/_popup.html",
        context={
            "user": user,
            "notifications": items,
            "notification_actors": await actor_users(db, items),
            "unread_count": await _notification_service.unread_count(db, user),
        },
    )


@router.get("/list/", response_class=HTMLResponse)
async def notification_list(
    request: Request,
    db: AsyncSession = DB_SESSION,
    state: str = Query("inbox"),
    kind: list[str] = Query(default_factory=list),
    project_key: str | None = Query(None, max_length=50),
    issue_ref: str | None = Query(None, max_length=80),
    cursor: str | None = Query(None, max_length=200),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
) -> Response:
    """One page of the inbox list with the list's filters, and a "load more" control carrying the next cursor.

    The same filters and answers as ``GET /api/v1/notifications/``: an unknown
    state or kind is a 422, a project or issue the reader cannot see a 404.
    """
    user_obj = await get_current_user_optional(request, db)
    if not user_obj:
        return login_redirect(request)
    user = cast("User", user_obj)
    filters = await _notification_service.build_filter(
        db, user, state=state, kinds=kind, project_key=project_key, issue_ref=issue_ref
    )
    page = await _notification_service.list_page(db, user, filters, cursor=cursor, limit=limit)
    next_query = None
    if page.next_cursor:
        next_query = list_query(
            state=state,
            kinds=list(filters.kinds),
            project_key=project_key,
            issue_ref=issue_ref,
            limit=limit,
            cursor=page.next_cursor,
        )
    return get_templates().TemplateResponse(
        request,
        "pages/notifications/_list.html",
        context={
            "user": user,
            "notifications": page.items,
            "notification_actors": await actor_users(db, page.items),
            "unread_count": page.unread_count,
            "next_cursor": page.next_cursor,
            "next_query": next_query,
            "first_page": cursor is None,
        },
    )
