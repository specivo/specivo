"""NotificationService: a user's inbox as the REST API, the HTML fragments and the pages use it.

Rows are written by :mod:`specivo.services.notification_writer` from domain
events; mail goes through :mod:`specivo.services.notification_email`. The state
operations and their live event (``notification.changed``, queued after
commit) live in :mod:`specivo.services.notification_store`; rendering in
:mod:`specivo.services.notification_render`. This service adds what the
callers share on top of them: turning ``project_key`` and ``issue_ref`` into
ids, the 404 for a row that is not the caller's, the ``PATCH`` semantics of
``read`` and ``done``, and rendering the rows for the reader.

Every read and write stays inside ``reader_inbox_clause``: the user's own
rows, narrowed to the authenticating API key's project limit and to the meetings
the reader may open now (for an agent acting for a person, that person too).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.models.notification import Notification
from specivo.models.user import User
from specivo.services.notification_render import NotificationView, render_notifications
from specivo.services.notification_store import (
    DEFAULT_LIMIT,
    Counts,
    NotificationFilter,
    NotificationStore,
    State,
)

#: Items the bell's popup shows.
POPUP_LIMIT = 8


@dataclass(slots=True)
class InboxPage:
    """One rendered page of the inbox."""

    items: list[NotificationView]
    next_cursor: str | None
    unread_count: int


class NotificationService:
    """A user's inbox: list, count, read, done and bulk changes, rendered for the reader."""

    def __init__(self) -> None:
        self._store = NotificationStore()

    # ------------------------------------------------------------------
    # Filters
    # ------------------------------------------------------------------

    async def build_filter(
        self,
        session: AsyncSession,
        user: User,
        *,
        state: str = "inbox",
        kinds: Sequence[str] = (),
        project_key: str | None = None,
        issue_ref: str | None = None,
    ) -> NotificationFilter:
        """The store filter for the list's query parameters.

        An unknown state or kind is a ``ValidationError`` (422). A project or
        issue the user cannot see is a ``NotFoundError`` (404), the answer the
        project and issue endpoints give for one that does not exist.
        """
        project_ids: tuple[int, ...] | None = None
        issue_id: int | None = None
        # The lookups also resolve retired keys and refs, and their "not found"
        # can name the project's current key or the issue's internal id. The
        # caller only ever learns of the key or ref as written.
        if project_key:
            from specivo.services.project_service import ProjectService

            try:
                project = await ProjectService().get_readable_by_key(session, project_key.upper(), user)
            except NotFoundError:
                raise NotFoundError(f"Project '{project_key}' not found", field="project_key") from None
            project_ids = (project.id,)
        if issue_ref:
            from specivo.services.issue_service import IssueService

            try:
                issue = await IssueService().get_by_display_key(session, issue_ref, user)
            except NotFoundError:
                raise NotFoundError(f"Issue '{issue_ref}' not found", field="issue_ref") from None
            issue_id = issue.id
        # NotificationFilter validates the state and the kinds.
        return NotificationFilter(
            state=state,  # type: ignore[arg-type]
            kinds=tuple(dict.fromkeys(kinds)),
            project_ids=project_ids,
            issue_id=issue_id,
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    async def list_page(
        self,
        session: AsyncSession,
        user: User,
        filters: NotificationFilter | None = None,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> InboxPage:
        """One page of the inbox, newest first, rendered for *user*, with the unread count."""
        page = await self._store.list_page(session, user.id, filters, cursor=cursor, limit=limit)
        return InboxPage(
            items=await render_notifications(session, user, page.items),
            next_cursor=page.next_cursor,
            unread_count=await self._store.unread_count(session, user.id),
        )

    async def popup_items(self, session: AsyncSession, user: User, limit: int = POPUP_LIMIT) -> list[NotificationView]:
        """The bell's list: up to *limit* inbox items, the unread ones first, each part newest first."""
        unread = (await self._store.list_page(session, user.id, NotificationFilter(state="unread"), limit=limit)).items
        rows: list[Notification] = list(unread)
        if len(rows) < limit:
            # Read rows fill the rest; asking for ``limit`` inbox rows is enough
            # because every unread row among them is already in ``rows``.
            seen = {r.id for r in rows}
            inbox = await self._store.list_page(session, user.id, NotificationFilter(state="inbox"), limit=limit)
            rows.extend(r for r in inbox.items if r.id not in seen)
            rows = rows[:limit]
        return await render_notifications(session, user, rows)

    async def get(self, session: AsyncSession, user: User, notification_id: int) -> NotificationView:
        """One of the user's notifications, rendered; ``NotFoundError`` for any other id."""
        row = await self._require(session, user, notification_id)
        [view] = await render_notifications(session, user, [row])
        return view

    async def counts(self, session: AsyncSession, user: User, project_ids: tuple[int, ...] | None = None) -> Counts:
        """Unread rows in total and per kind; only of *project_ids* when given (``build_filter`` resolves a key)."""
        return await self._store.counts(session, user.id, project_ids)

    async def unread_count(self, session: AsyncSession, user: User) -> int:
        return await self._store.unread_count(session, user.id)

    # ------------------------------------------------------------------
    # State changes (the store queues ``notification.changed`` for each)
    # ------------------------------------------------------------------

    async def change_state(
        self,
        session: AsyncSession,
        user: User,
        notification_id: int,
        *,
        read: bool | None = None,
        done: bool | None = None,
    ) -> NotificationView:
        """Set ``read`` and/or ``done`` on one row and return it as it is now.

        ``done: true`` also marks the row read, so ``done: true`` with
        ``read: false`` is a ``ValidationError``. ``done`` is applied first:
        ``{"done": false, "read": false}`` brings a done row back unread. Marking
        a row unread (or undone) can merge it into another unread row of its
        group; the row returned is then the surviving one, whose id differs.
        Marking unread a row that is done changes nothing (it is not in the
        inbox); undo ``done`` in the same call.
        """
        if read is None and done is None:
            raise ValidationError("Give read and/or done", field="read")
        if done is True and read is False:
            raise ValidationError("A notification marked done is read", field="read")
        await self._require(session, user, notification_id)
        current = notification_id
        if done is True:
            await self._store.mark_done(session, user.id, [current])
        elif done is False:
            current = (await self._store.mark_undone(session, user.id, [current])).get(current, current)
        if read is True and done is not True:
            await self._store.mark_read(session, user.id, [current])
        elif read is False:
            current = (await self._store.mark_unread(session, user.id, [current])).get(current, current)
        row = await self._require(session, user, current)
        await session.refresh(row)
        [view] = await render_notifications(session, user, [row])
        return view

    async def bulk(
        self,
        session: AsyncSession,
        user: User,
        action: str,
        *,
        ids: Collection[int] | None = None,
        filters: NotificationFilter | None = None,
    ) -> tuple[int, int]:
        """Apply *action* to the rows *ids* or *filters* select; returns ``(updated, unread count)``.

        Ids that are not the user's (or outside the API key's limit) are
        skipped, never changed: a client may hold ids that a merge or the
        retention task has removed since.
        """
        updated = await self._store.apply(session, user.id, action, ids=ids, filters=filters)
        return updated, await self._store.unread_count(session, user.id)

    async def mark_read_for_issue(self, session: AsyncSession, user: User, issue_id: int) -> int:
        """Mark the user's unread rows about *issue_id* read (opening the issue page)."""
        return await self._store.mark_read_for_issue(session, user.id, issue_id)

    # ------------------------------------------------------------------

    async def _require(self, session: AsyncSession, user: User, notification_id: int) -> Notification:
        row = await self._store.get(session, user.id, notification_id)
        if row is None:
            raise NotFoundError("Notification not found")
        return row


__all__ = ["POPUP_LIMIT", "InboxPage", "NotificationService", "State"]
