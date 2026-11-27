"""NotificationService: read and mark a user's in-app notifications (the inbox page, the dashboard, REST).

Rows are written by :mod:`specivo.services.notification_writer` from domain
events; mail goes through :mod:`specivo.services.notification_mail`; state
changes live in :mod:`specivo.services.notification_store`.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.notification import Notification
from specivo.services.notification_store import NotificationFilter, NotificationStore


class NotificationService:
    """A user's inbox: list, count, mark read."""

    def __init__(self) -> None:
        self._store = NotificationStore()

    async def list_notifications(
        self,
        session: AsyncSession,
        user_id: int,
        *,
        unread_only: bool = False,
        limit: int = 25,
        cursor: str | None = None,
    ) -> tuple[list[Notification], str | None]:
        """One page of the user's inbox, newest first, and the cursor of the next page.

        Narrowed to the authenticating API key's project limit (``inbox_clause``).
        """
        page = await self._store.list_page(
            session,
            user_id,
            NotificationFilter(state="unread" if unread_only else "inbox"),
            cursor=cursor,
            limit=limit,
        )
        return page.items, page.next_cursor

    async def get_unread_count(self, session: AsyncSession, user_id: int) -> int:
        """Count unread notifications for a user."""
        return await self._store.unread_count(session, user_id)

    async def mark_read(
        self,
        session: AsyncSession,
        notification_id: int,
        user_id: int,
    ) -> Notification | None:
        """Mark a single notification as read. Returns None if it is not the user's."""
        notif = await self._store.get(session, user_id, notification_id)
        if notif is None:
            return None
        if notif.is_unread:
            await self._store.mark_read(session, user_id, [notification_id])
            await session.refresh(notif)
        return notif

    async def mark_all_read(self, session: AsyncSession, user_id: int) -> int:
        """Mark all unread notifications as read for a user. Returns count."""
        return await self._store.apply(session, user_id, "read", filters=NotificationFilter(state="unread"))
