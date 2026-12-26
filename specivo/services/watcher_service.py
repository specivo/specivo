"""WatcherService — manage issue watchers (subscriptions)."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services import agent_write_guard

logger = logging.getLogger(__name__)


class WatcherService:
    """Service layer for watching/unwatching issues."""

    async def watch(self, session: AsyncSession, issue: Issue, user: User) -> Watcher:
        """Subscribe *user*, who may see *issue*, to it.

        If the user is already watching, returns the existing watcher
        (idempotent). An agent's person must see the issue too
        (``agent_write_guard.issue_watch``).
        """
        await agent_write_guard.issue_watch(session, user, issue)
        return await self._subscribe(session, issue, user)

    async def _subscribe(self, session: AsyncSession, issue: Issue, user: User) -> Watcher:
        existing = await session.execute(
            select(Watcher).where(
                Watcher.issue_id == issue.id,
                Watcher.user_id == user.id,
            )
        )
        watcher = existing.scalar_one_or_none()
        if watcher is not None:
            return watcher

        try:
            watcher = Watcher(issue_id=issue.id, wiki_page_id=None, user_id=user.id)
            session.add(watcher)
            await session.flush()
        except IntegrityError:
            await session.rollback()
            result = await session.execute(
                select(Watcher).where(Watcher.issue_id == issue.id, Watcher.user_id == user.id)
            )
            watcher = result.scalar_one()

        logger.debug("User %d is now watching issue %s", user.id, issue.display_key)
        return watcher

    async def unwatch(self, session: AsyncSession, issue: Issue, user: User) -> None:
        """Unsubscribe a user from an issue.

        No-op if the user is not watching. An agent's person must see the
        issue (``agent_write_guard.issue_watch``).
        """
        await agent_write_guard.issue_watch(session, user, issue)
        result = await session.execute(
            select(Watcher).where(
                Watcher.issue_id == issue.id,
                Watcher.user_id == user.id,
            )
        )
        watcher = result.scalar_one_or_none()
        if watcher is not None:
            await session.delete(watcher)
            await session.flush()
            logger.debug("User %d unwatched issue %s", user.id, issue.display_key)

    async def is_watching(self, session: AsyncSession, issue: Issue, user: User) -> bool:
        """Return True if the user is currently watching the issue."""
        result = await session.execute(
            select(Watcher).where(
                Watcher.issue_id == issue.id,
                Watcher.user_id == user.id,
            )
        )
        return result.scalar_one_or_none() is not None

    async def list_watchers(self, session: AsyncSession, issue: Issue, viewer: User | None = None) -> list[User]:
        """Return the list of users watching the issue, ordered by user id.

        Pass *viewer* when the list is shown to someone: it is then limited to
        the users *viewer* may list (``user_listing.visible_users_clause``).
        Without it the list is complete, for notification delivery.

        Uses a single JOIN to fetch User rows directly — avoids the two-query
        pattern (watchers + selectinload user).
        """
        stmt = (
            select(User).join(Watcher, Watcher.user_id == User.id).where(Watcher.issue_id == issue.id).order_by(User.id)
        )
        if viewer is not None:
            from specivo.services.user_listing import visible_users_clause

            visible = await visible_users_clause(session, viewer)
            if visible is not None:
                stmt = stmt.where(visible)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def watch_many(self, session: AsyncSession, issue: Issue, user_ids: Sequence[int]) -> list[int]:
        """Subscribe those of *user_ids* who may see *issue*, in one insert; returns who now watches.

        For a system writer (issue mirroring) choosing watchers for a new issue:
        nobody acts for an agent here, so there is no agent guard. Existing
        watchers stay as they are.
        """
        if not user_ids:
            return []
        from specivo.services.issue_service import IssueService

        viewers = [user.id for user in await IssueService().users_who_can_view(session, issue, list(user_ids))]
        if viewers:
            await session.execute(
                pg_insert(Watcher)
                .values([{"issue_id": issue.id, "wiki_page_id": None, "user_id": uid} for uid in viewers])
                .on_conflict_do_nothing(index_elements=["issue_id", "user_id"])
            )
        return viewers

    async def auto_watch(self, session: AsyncSession, issue: Issue, user: User) -> None:
        """Auto-subscribe a user to an issue (called on create and assignment).

        Idempotent — safe to call multiple times for the same user/issue pair.
        Part of the create or the edit that calls it, which ran its own guard.
        """
        await self._subscribe(session, issue, user)
