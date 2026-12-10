"""The priority an issue, a recurring template or an occurrence override names: one check for every path.

A priority sent by a caller must exist and be active (422 naming the field,
never a database error). Callers that keep history or a template saved
earlier (the import, the recurring generator) ask for existence only: a
priority switched off since stays on what already uses it.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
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
