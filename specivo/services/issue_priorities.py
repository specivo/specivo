"""The priority an issue, a recurring template or an occurrence override names: one check for every path.

A priority sent by a caller must exist and be active (422 naming the field,
never a database error). Callers that keep history or a template saved
earlier (the import, the recurring generator) ask for existence only: a
priority switched off since stays on what already uses it.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.lookups import IssuePriority


async def require_priority(
    session: AsyncSession, priority_id: int, *, field: str = "priority_id", active: bool = True
) -> None:
    """Refuse (422 on *field*) a priority that does not exist, or with *active* one that is switched off."""
    stmt = select(IssuePriority.id).where(IssuePriority.id == priority_id)
    if active:
        stmt = stmt.where(IssuePriority.active.is_(True))
    if await session.scalar(stmt) is None:
        message = _("Unknown or inactive priority") if active else _("Unknown priority")
        raise ValidationError(message, field=field)


async def find_default_priority_id(session: AsyncSession) -> int | None:
    """The priority of an issue that names none: the active default one, else the first active one, if any."""
    priority_id = await session.scalar(
        select(IssuePriority.id).where(IssuePriority.is_default.is_(True), IssuePriority.active.is_(True)).limit(1)
    )
    if priority_id is None:
        priority_id = await session.scalar(
            select(IssuePriority.id).where(IssuePriority.active.is_(True)).order_by(IssuePriority.position).limit(1)
        )
    return priority_id


async def default_priority_id(session: AsyncSession) -> int:
    """:func:`find_default_priority_id` for a write, which needs one: 422 while no priority is active."""
    priority_id = await find_default_priority_id(session)
    if priority_id is None:
        raise AppError(
            code="validation_error", message=_("No issue priorities found; run seed data first"), status_code=422
        )
    return priority_id
