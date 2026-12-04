"""SavedFilterService — CRUD for named filter presets."""

from __future__ import annotations

import logging

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.models.saved_filter import SavedFilter
from specivo.models.user import User
from specivo.schemas.saved_filter import SavedFilterCreate, SavedFilterUpdate
from specivo.services import acting_principal
from specivo.services.api_key_scope import admin_reaches

logger = logging.getLogger(__name__)


class SavedFilterService:
    """Service layer for saved filter CRUD operations."""

    async def create(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
        data: SavedFilterCreate,
    ) -> SavedFilter:
        """Create a new saved filter for the given user and project."""
        saved_filter = SavedFilter(
            name=data.name,
            user_id=user.id,
            project_id=project_id,
            filter_definition=data.filter_definition,
            is_public=data.is_public,
        )
        session.add(saved_filter)
        await session.flush()
        logger.debug("Created saved filter %d for user %d", saved_filter.id, user.id)
        return saved_filter

    async def list_for_project(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
    ) -> list[SavedFilter]:
        """Return the user's private filters + all public filters for a project."""
        result = await session.execute(
            select(SavedFilter)
            .where(
                SavedFilter.project_id == project_id,
                or_(
                    SavedFilter.user_id == user.id,
                    SavedFilter.is_public.is_(True),
                ),
            )
            .order_by(SavedFilter.position, SavedFilter.name)
        )
        return list(result.scalars().all())

    async def get_visible(
        self,
        session: AsyncSession,
        filter_id: int,
        project_id: int,
        user: User,
    ) -> SavedFilter:
        """Return saved filter *filter_id* of *project_id* if *user* may read it, else raise NotFoundError.

        Readable are the filters :meth:`list_for_project` lists: the user's
        own and the public ones (admins read every filter). A filter of
        another project, or someone else's private one, is not found, so ids
        cannot be probed through a project the caller can reach. An
        administrator agent working for a non-admin person is no admin here;
        its refusal is audited.
        """
        result = await session.execute(
            select(SavedFilter).where(SavedFilter.id == filter_id, SavedFilter.project_id == project_id)
        )
        saved_filter = result.scalar_one_or_none()
        if saved_filter is None:
            raise NotFoundError(f"Saved filter {filter_id} not found")
        if not (saved_filter.user_id == user.id or saved_filter.is_public or admin_reaches(user, project_id)):
            await acting_principal.audit_held_back_admin(session, user)
            raise NotFoundError(f"Saved filter {filter_id} not found")
        return saved_filter

    @staticmethod
    async def _require_owner_or_admin(session: AsyncSession, saved_filter: SavedFilter, user: User, verb: str) -> None:
        """Raise 403 unless *user* owns *saved_filter* or is an admin there (an admin agent's person must be one)."""
        if saved_filter.user_id == user.id or admin_reaches(user, saved_filter.project_id):
            return
        await acting_principal.refuse_held_back_admin(session, user)
        raise PermissionDeniedError(f"Only the filter owner or an admin can {verb} this filter")

    async def update(
        self,
        session: AsyncSession,
        saved_filter: SavedFilter,
        data: SavedFilterUpdate,
        user: User,
    ) -> SavedFilter:
        """Update a saved filter. Only owner or admin may update."""
        await self._require_owner_or_admin(session, saved_filter, user, "edit")

        if data.name is not None:
            saved_filter.name = data.name
        if data.filter_definition is not None:
            saved_filter.filter_definition = data.filter_definition
        if data.is_public is not None:
            saved_filter.is_public = data.is_public

        await session.flush()
        await session.refresh(saved_filter)
        logger.debug("Updated saved filter %d", saved_filter.id)
        return saved_filter

    async def delete(
        self,
        session: AsyncSession,
        saved_filter: SavedFilter,
        user: User,
    ) -> None:
        """Delete a saved filter. Only owner or admin may delete."""
        await self._require_owner_or_admin(session, saved_filter, user, "delete")

        await session.delete(saved_filter)
        await session.flush()
        logger.debug("Deleted saved filter %d", saved_filter.id)
