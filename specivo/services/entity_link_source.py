"""Load the text, owner and date of an entity link source."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.entity_link import SOURCE_ISSUE, SOURCE_JOURNAL, SOURCE_WIKI_PAGE
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.entity_link_model import NodeKey
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE


@dataclass(slots=True)
class TextLinkSource:
    source_type: str
    source_id: int
    project_id: int
    text: str
    created_at: datetime
    # The entity whose text this is: an issue or a wiki page (a comment's parent).
    owner: NodeKey
    # Files a bare filename may name, as the renderer resolves them for this text.
    file_scope: str  # "issue" (the issue and its comments) or "project" (wiki pages)


def wiki_created_at(page: Any = WikiPage) -> ColumnElement[datetime]:
    """The first recorded date of a page, including the first revision of an imported wiki."""
    first_version = (
        select(WikiContent.created_at)
        .where(WikiContent.page_id == page.id)
        .order_by(WikiContent.version)
        .limit(1)
        .correlate(page)
        .scalar_subquery()
    )
    return func.least(page.created_at, first_version)


async def load_source(session: AsyncSession, source_type: str, source_id: int) -> TextLinkSource | None:
    if source_type == SOURCE_ISSUE:
        row = (
            await session.execute(
                select(Issue.project_id, Issue.description, Issue.created_at).where(Issue.id == source_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return TextLinkSource(
            source_type, source_id, row.project_id, row.description or "", row.created_at, (ISSUE, source_id), "issue"
        )
    if source_type == SOURCE_JOURNAL:
        return await _journal_source(session, source_id)
    if source_type == SOURCE_WIKI_PAGE:
        return await _wiki_source(session, source_id)
    raise ValueError(f"Unknown link source type: {source_type!r}")


async def _journal_source(session: AsyncSession, source_id: int) -> TextLinkSource | None:
    row = (
        await session.execute(
            select(Journal.notes, Journal.issue_id, Journal.wiki_page_id, Journal.created_at).where(
                Journal.id == source_id
            )
        )
    ).one_or_none()
    if row is None:
        return None
    if row.issue_id is not None:
        owner: NodeKey = (ISSUE, row.issue_id)
        scope = "issue"
        project = select(Issue.project_id).where(Issue.id == row.issue_id)
    else:
        owner = (WIKI_PAGE, row.wiki_page_id)
        scope = "project"
        project = (
            select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == row.wiki_page_id)
        )
    project_id = await session.scalar(project)
    if project_id is None:
        return None
    return TextLinkSource(SOURCE_JOURNAL, source_id, project_id, row.notes or "", row.created_at, owner, scope)


async def _wiki_source(session: AsyncSession, source_id: int) -> TextLinkSource | None:
    current_body = (
        select(WikiContent.text).where(WikiContent.page_id == WikiPage.id, WikiContent.is_current).scalar_subquery()
    )
    row = (
        await session.execute(
            select(Wiki.project_id, current_body, wiki_created_at())
            .join(WikiPage, WikiPage.wiki_id == Wiki.id)
            .where(WikiPage.id == source_id, WikiPage.deleted_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        return None
    project_id, body, created_at = row
    return TextLinkSource(
        SOURCE_WIKI_PAGE, source_id, project_id, body or "", created_at, (WIKI_PAGE, source_id), "project"
    )
