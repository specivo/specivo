"""Description history queries for the issue page."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from specivo.models.journal import Journal, JournalDetail
from specivo.services.journal_service import JournalService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.user import User


async def description_history_columns(session: AsyncSession, issue: Issue, reader: User) -> dict[str, Any]:
    """Scalar subqueries for a page's query: how many description versions *reader* may read, and the latest's id.

    They count the whole history, not only the entries on the activity page.
    """
    readable = await JournalService().readable_clause(session, reader, issue.project_id)
    versions = (
        select(Journal.id)
        .join(JournalDetail, JournalDetail.journal_id == Journal.id)
        .where(Journal.issue_id == issue.id, JournalDetail.prop_key == "description", readable)
    )
    return {
        "description_versions": select(func.count()).select_from(versions.subquery()).scalar_subquery(),
        "latest_description_id": versions.order_by(Journal.created_at.desc(), Journal.id.desc())
        .limit(1)
        .scalar_subquery(),
    }


async def read_description_change(db: AsyncSession, issue: Issue, journal_id: int, user: User) -> JournalDetail | None:
    """The description change recorded in *journal_id*, if that journal belongs to *issue*.

    The journal id comes from the URL, so it must be checked against the issue
    whose access was verified; private journals need View private notes (or
    to be the reader's own), as in the activity feed.
    """
    stmt = (
        select(JournalDetail)
        .join(Journal, JournalDetail.journal_id == Journal.id)
        .where(
            JournalDetail.journal_id == journal_id,
            JournalDetail.prop_key == "description",
            Journal.issue_id == issue.id,
        )
    )
    stmt = stmt.where(await JournalService().readable_clause(db, user, issue.project_id))
    return (await db.execute(stmt)).scalars().first()
