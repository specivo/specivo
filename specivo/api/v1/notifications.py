"""Notification preferences and in-app notifications API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.security import get_current_user
from specivo.models.notification import NotificationPreference
from specivo.models.user import User
from specivo.schemas.notification import (
    MarkAllReadOut,
    NotificationListOut,
    NotificationOut,
    NotificationPreferenceOut,
    NotificationPreferenceUpdate,
    UnreadCountOut,
)
from specivo.services.api_key_scope import project_in_scope, scope_clause
from specivo.services.notification_render import render_notifications
from specivo.services.notification_service import NotificationService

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
# In-app notification inbox endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/notifications/",
    response_model=NotificationListOut,
)
async def list_notifications(
    unread_only: bool = Query(default=False),
    cursor: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=25, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> NotificationListOut:
    """List the current user's in-app notifications (newest first), one page per cursor."""
    items, next_cursor = await _notification_service.list_notifications(
        db, user_id=current_user.id, unread_only=unread_only, limit=limit, cursor=cursor
    )
    views = await render_notifications(db, current_user, items)
    return NotificationListOut(
        items=[NotificationOut.model_validate(v) for v in views],
        next_cursor=next_cursor,
        unread_count=await _notification_service.get_unread_count(db, current_user.id),
    )


@router.get(
    "/notifications/unread-count/",
    response_model=UnreadCountOut,
)
async def get_unread_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> UnreadCountOut:
    """Return the number of unread notifications for the current user."""
    count = await _notification_service.get_unread_count(db, current_user.id)
    return UnreadCountOut(count=count)


@router.patch(
    "/notifications/{notification_id}/read/",
    response_model=NotificationOut,
)
async def mark_notification_read(
    notification_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> NotificationOut:
    """Mark a single notification as read."""
    notif = await _notification_service.mark_read(db, notification_id, current_user.id)
    if notif is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    [view] = await render_notifications(db, current_user, [notif])
    return NotificationOut.model_validate(view)


@router.post(
    "/notifications/mark-all-read/",
    response_model=MarkAllReadOut,
)
async def mark_all_notifications_read(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> MarkAllReadOut:
    """Mark all of the current user's notifications as read."""
    count = await _notification_service.mark_all_read(db, current_user.id)
    return MarkAllReadOut(marked=count)
