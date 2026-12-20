"""The status an issue or a recurring template names: it must exist (422 naming the field, never a database error).

Checked before the workflow judges the status and before anything is
written, on every path that takes a status from a caller: a new issue, a
recurring template and an issue update.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.lookups import IssueStatus


async def require_status(session: AsyncSession, status_id: int, *, field: str = "status_id") -> None:
    """Refuse (422 on *field*) a status that does not exist."""
    if await session.scalar(select(IssueStatus.id).where(IssueStatus.id == status_id)) is None:
        raise ValidationError(_("Unknown status"), field=field)
