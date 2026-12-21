"""Find projects whose bracket links need to be re-resolved after a project key changes."""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import KIND_WIKI_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.wiki import Wiki, WikiContent, WikiPage


async def request_key_refresh(session: AsyncSession, key: str, *, deleted_project_id: int | None = None) -> None:
    """Mark source scopes for backfill in the same transaction as the key change.

    A prefix can have no stored row, so consult the saved text. The SQL
    matches candidate scopes only. The rebuild still parses Markdown and
    applies the usual visibility rules when readers see the result.
    """
    prefix = rf"\[\[[[:space:]]*{key}[[:space:]]*:"
    comment_issue = select(Issue.project_id).join(Journal, Journal.issue_id == Issue.id)
    latest_body = (
        select(WikiContent.text)
        .where(WikiContent.page_id == WikiPage.id)
        .order_by(WikiContent.version.desc())
        .limit(1)
        .scalar_subquery()
    )
    wiki = select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.deleted_at.is_(None))
    sources = [
        select(Issue.project_id).where(Issue.description.regexp_match(prefix, flags="i")),
        comment_issue.where(Journal.notes.regexp_match(prefix, flags="i")),
        wiki.join(Journal, Journal.wiki_page_id == WikiPage.id).where(Journal.notes.regexp_match(prefix, flags="i")),
        wiki.where(latest_body.regexp_match(prefix, flags="i")),
    ]
    if deleted_project_id is not None:
        # Includes links written with any of the deleting project's retired keys.
        sources.append(
            select(EntityLink.source_project_id).where(
                EntityLink.target_project_id == deleted_project_id,
                EntityLink.kind == KIND_WIKI_LINK,
                EntityLink.source_project_id != deleted_project_id,
            )
        )
    candidates = sources[0].union(*sources[1:])
    await session.execute(
        update(Project)
        .where(Project.id.in_(candidates))
        .values(links_key_refresh_at=func.clock_timestamp(), updated_at=Project.updated_at)
        .execution_options(synchronize_session=False)
    )
