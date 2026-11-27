"""Notification preferences and the in-app notification inbox API.

The inbox routes are account-wide: each answers for the caller's own rows
only, narrowed to a project-limited API key's projects, and a row that is not
the caller's answers 404. Items are rendered in the request's language. Every
state change queues ``notification.changed`` on the caller's user topic after
commit; the store does that, so the routes never publish themselves.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION, DbSession
from specivo.core.exceptions import NotFoundError
from specivo.core.security import get_current_user
from specivo.models.notification import NotificationPreference
from specivo.models.user import User
from specivo.schemas.notification import (
    MAX_NOTIFICATION_ID,
    NotificationBulkIn,
    NotificationBulkOut,
    NotificationCountsOut,
    NotificationListOut,
    NotificationOut,
    NotificationPreferenceOut,
    NotificationPreferenceUpdate,
    NotificationStateIn,
)
from specivo.services.api_key_scope import project_in_scope, scope_clause
from specivo.services.notification_service import NotificationService
from specivo.services.notification_store import DEFAULT_LIMIT, MAX_LIMIT

router = APIRouter(tags=["notifications"])

_notification_service = NotificationService()


@router.get(
    "/notification-preferences/",
    response_model=list[NotificationPreferenceOut],
)
async def list_notification_preferences(
    project_key: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[NotificationPreferenceOut]:
    """List the current user's notification preferences.

    Optionally filter by project_key.
    """
    stmt = select(NotificationPreference).where(NotificationPreference.user_id == current_user.id)
    # A project-limited API key reads the preferences of its projects only.
    limit = scope_clause(NotificationPreference.project_id)
    if limit is not None:
        stmt = stmt.where(limit)

    if project_key is not None:
        from specivo.models.project import Project

        proj_result = await db.execute(select(Project.id).where(Project.key == project_key.upper()))
        project_id = proj_result.scalar_one_or_none()
        if project_id is not None:
            stmt = stmt.where(NotificationPreference.project_id == project_id)
        else:
            return []

    stmt = stmt.order_by(NotificationPreference.project_id.nulls_first(), NotificationPreference.category)
    result = await db.execute(stmt)
    return [NotificationPreferenceOut.model_validate(p, from_attributes=True) for p in result.scalars()]


@router.patch(
    "/notification-preferences/",
    response_model=NotificationPreferenceOut,
)
async def update_notification_preference(
    data: NotificationPreferenceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> NotificationPreferenceOut:
    """Create or update one category's channels for the current user.

    Upserts based on (user_id, project_id, category). A project-limited API
    key may set preferences for its projects only, not the global ones.
    """
    if not project_in_scope(data.project_id):
        raise NotFoundError("Project not found")
    stmt = select(NotificationPreference).where(
        NotificationPreference.user_id == current_user.id,
        NotificationPreference.category == data.category,
    )
    if data.project_id is not None:
        stmt = stmt.where(NotificationPreference.project_id == data.project_id)
    else:
        stmt = stmt.where(NotificationPreference.project_id.is_(None))

    result = await db.execute(stmt)
    pref = result.scalar_one_or_none()

    if pref is None:
        pref = NotificationPreference(
            user_id=current_user.id,
            project_id=data.project_id,
            category=data.category,
            in_app=data.in_app,
            email=data.email,
        )
        db.add(pref)
    else:
        pref.in_app = data.in_app
        pref.email = data.email

    await db.flush()
    await db.refresh(pref)
    return NotificationPreferenceOut.model_validate(pref, from_attributes=True)


# ---------------------------------------------------------------------------
# In-app notification inbox
# ---------------------------------------------------------------------------

#: A notification id in the path, refused (422) outside the BIGINT range like the bulk ids.
NotificationId = Annotated[int, Path(ge=1, le=MAX_NOTIFICATION_ID)]


@router.get("/notifications/", response_model=NotificationListOut)
async def list_notifications(
    db: DbSession,
    state: str = Query(default="inbox", description="inbox (not done), unread, done or all"),
    kind: list[str] = Query(default_factory=list, description="One or more kinds; all when absent"),
    project_key: str | None = Query(default=None, max_length=50),
    issue_ref: str | None = Query(default=None, max_length=80),
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    current_user: User = Depends(get_current_user),
) -> NotificationListOut:
    """List the caller's notifications, newest first, one page per cursor.

    Filters combine. An unknown state or kind is a 422; a project or issue the
    caller cannot see is a 404.
    """
    filters = await _notification_service.build_filter(
        db, current_user, state=state, kinds=kind, project_key=project_key, issue_ref=issue_ref
    )
    page = await _notification_service.list_page(db, current_user, filters, cursor=cursor, limit=limit)
    return NotificationListOut(
        items=[NotificationOut.model_validate(v) for v in page.items],
        next_cursor=page.next_cursor,
        unread_count=page.unread_count,
    )


@router.get("/notifications/counts/", response_model=NotificationCountsOut)
async def notification_counts(
    db: DbSession,
    current_user: User = Depends(get_current_user),
    project_key: str | None = Query(None, max_length=50),
) -> NotificationCountsOut:
    """Unread notifications in total and per kind (every kind listed, zero included).

    With ``project_key``, only that project's (a project the caller cannot see is a 404).
    """
    project_ids = None
    if project_key:
        project_ids = (await _notification_service.build_filter(db, current_user, project_key=project_key)).project_ids
    counts = await _notification_service.counts(db, current_user, project_ids)
    return NotificationCountsOut(total=counts.total, by_kind=counts.by_kind)


@router.post("/notifications/bulk/", response_model=NotificationBulkOut)
async def bulk_change_notifications(
    data: NotificationBulkIn,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> NotificationBulkOut:
    """Read, unread, done or undone on many rows: the ``ids`` given or the rows ``filter`` selects.

    "Mark all read" is ``{"action": "read", "filter": {"state": "unread"}}``.
    Ids that are not the caller's are skipped. Answers how many rows changed
    and the caller's new unread count.
    """
    filters = None
    if data.filter is not None:
        filters = await _notification_service.build_filter(
            db,
            current_user,
            state=data.filter.state,
            kinds=data.filter.kind,
            project_key=data.filter.project_key,
            issue_ref=data.filter.issue_ref,
        )
    updated, unread = await _notification_service.bulk(db, current_user, data.action, ids=data.ids, filters=filters)
    return NotificationBulkOut(updated=updated, unread_count=unread)


@router.get("/notifications/{notification_id}/", response_model=NotificationOut)
async def get_notification(
    notification_id: NotificationId,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> NotificationOut:
    """One of the caller's notifications."""
    return NotificationOut.model_validate(await _notification_service.get(db, current_user, notification_id))


@router.patch("/notifications/{notification_id}/", response_model=NotificationOut)
async def change_notification_state(
    notification_id: NotificationId,
    data: NotificationStateIn,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> NotificationOut:
    """Set ``read`` and/or ``done``. ``done: true`` implies read.

    Marking unread (or undone) can merge the row into another unread row of
    its group; the item returned is then the surviving row, with its own id.
    """
    view = await _notification_service.change_state(db, current_user, notification_id, read=data.read, done=data.done)
    return NotificationOut.model_validate(view)
