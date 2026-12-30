"""SettingsService — global application key/value settings."""

from __future__ import annotations

import logging
from collections.abc import Mapping

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.lock_namespaces import LockNamespace
from specivo.models.setting import Setting

logger = logging.getLogger(__name__)


async def lock_settings_writes(session: AsyncSession) -> None:
    """Wait for the settings write lock, held until the transaction ends.

    Call it before a transaction inserts, updates, deletes or locks (``FOR UPDATE``) a setting row. Writers then queue
    on this one lock before they take any row lock, so two transactions that write overlapping settings in different
    orders wait for each other instead of deadlocking.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, 0)"), {"namespace": int(LockNamespace.SETTINGS_WRITE)}
    )


async def upsert_settings(
    session: AsyncSession, values: Mapping[str, str | None], *, only_if_changed: bool = False
) -> None:
    """Insert or update *values* under the settings write lock, one key after another in sorted order.

    ``only_if_changed`` leaves a row whose value is already the same untouched (no new row version).
    """
    await lock_settings_writes(session)
    for key in sorted(values):
        stmt = pg_insert(Setting).values(key=key, value=values[key])
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value": stmt.excluded.value},
                where=Setting.value.is_distinct_from(stmt.excluded.value) if only_if_changed else None,
            )
        )


class SettingsService:
    """Service layer for reading and updating global settings."""

    async def get_all(self, session: AsyncSession) -> dict[str, str | None]:
        """Return all settings as a key→value dict."""
        result = await session.execute(select(Setting))
        rows = result.scalars().all()
        return {row.key: row.value for row in rows}

    async def get(self, session: AsyncSession, key: str, default: str | None = None) -> str | None:
        """Return a single setting's value, or *default* if unset."""
        result = await session.execute(select(Setting.value).where(Setting.key == key))
        value = result.scalar_one_or_none()
        return value if value is not None else default

    async def get_avatar_palette(self, session: AsyncSession) -> list[str]:
        """Return the avatar color palette from settings, with fallback."""
        import json

        all_settings = await self.get_all(session)
        raw = all_settings.get("avatar_color_palette")
        if raw:
            try:
                palette = json.loads(raw)
                if isinstance(palette, list) and palette:
                    return palette
            except json.JSONDecodeError, TypeError:
                pass
        from specivo.core.constants import DEFAULT_AVATAR_PALETTE

        return list(DEFAULT_AVATAR_PALETTE)

    async def set_many(self, session: AsyncSession, updates: dict[str, str | None]) -> dict[str, str | None]:
        """Upsert multiple settings.  Returns the full updated settings dict.

        Keys not in ``updates`` are left unchanged.
        A value of ``None`` clears the setting (stored as NULL).
        """
        await upsert_settings(session, updates)
        await session.flush()
        logger.info("Updated settings: %s", list(updates.keys()))
        return await self.get_all(session)

    async def get_dashboard_stats(self, session: AsyncSession) -> dict[str, int]:
        """Return admin dashboard stat counts."""
        from specivo.models.project import Project
        from specivo.models.user import User
        from specivo.services.anonymous_user_service import real_users_clause

        total_users = (
            await session.execute(select(func.count()).select_from(User).where(real_users_clause()))
        ).scalar_one()
        active_projects = (
            await session.execute(
                select(func.count()).select_from(Project).where(Project.status == 1, Project.deleting_at.is_(None))
            )
        ).scalar_one()

        return {
            "total_users": total_users,
            "active_projects": active_projects,
        }
