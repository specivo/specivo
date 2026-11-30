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

from specivo.core.database import DbSession
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.notification import (
    MAX_NOTIFICATION_ID,
    NotificationBulkIn,
    NotificationBulkOut,
    NotificationCountsOut,
    NotificationListOut,
    NotificationOut,
    NotificationPreferencesIn,
    NotificationPreferencesOut,
    NotificationStateIn,
)
from specivo.services import notification_preferences
from specivo.services.notification_service import NotificationService
from specivo.services.notification_store import DEFAULT_LIMIT, MAX_LIMIT

router = APIRouter(tags=["notifications"])

_notification_service = NotificationService()


@router.get("/notification-preferences/", response_model=NotificationPreferencesOut)
async def get_notification_preferences(
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> NotificationPreferencesOut:
    """The caller's effective notification preferences, defaults filled in.

    ``projects`` lists the per-project overrides (only the categories each
    overrides) of the projects the caller may reach; a project-limited API key
    sees its projects only.
    """
    return await notification_preferences.read_preferences(db, current_user)


@router.put("/notification-preferences/", response_model=NotificationPreferencesOut)
async def put_notification_preferences(
    data: NotificationPreferencesIn,
    db: DbSession,
    current_user: User = Depends(get_current_user),
) -> NotificationPreferencesOut:
    """Change the caller's notification preferences; answers the new effective document.

    Keys left out are unchanged. ``categories`` sets the global choice per
    category; a ``projects`` entry replaces that project's overrides (``null``
    removes them). An unknown category or channel, or ``direct.in_app`` false,
    is a 422; a project the caller cannot see is a 404. A project-limited API
    key may change only its projects' overrides (403 for the rest).
    """
    return await notification_preferences.update_preferences(db, current_user, data)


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
