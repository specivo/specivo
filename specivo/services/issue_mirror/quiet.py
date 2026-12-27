"""How often people are told what the mirror writes on one issue.

An outsider can edit, close, reopen and comment as often as the forge lets
them. Everything is written, but past
:data:`~specivo.core.constants.ISSUE_MIRROR_NOTICES_PER_HOUR` entries on one
issue within an hour nobody is notified of the next ones, in the app or by
mail. Counted from the issue's history (``journals.source = 'forge'``), so
a retried delivery counts once and no other issue is affected. What people of
the project write on the issue is always told.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import ISSUE_MIRROR_NOTICES_PER_HOUR
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import JOURNAL_SOURCE_FORGE, Journal
from specivo.services.notification_writer import muted


@asynccontextmanager
async def bounded(session: AsyncSession, issue: Issue) -> AsyncIterator[None]:
    """Write to *issue* for the mirror inside the block; without notifications past the hourly number."""
    recent = (
        select(Journal.id)
        .where(
            Journal.issue_id == issue.id,
            Journal.source == JOURNAL_SOURCE_FORGE,
            Journal.created_at > utcnow() - timedelta(hours=1),
        )
        .limit(ISSUE_MIRROR_NOTICES_PER_HOUR)
        .subquery()
    )
    written = await session.scalar(select(func.count()).select_from(recent)) or 0
    if written < ISSUE_MIRROR_NOTICES_PER_HOUR:
        yield
        return
    with muted(session):
        yield
