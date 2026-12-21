"""Suggest live wiki pages for a Markdown link in a project's editor."""

from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.schemas.wiki import WikiLinkSuggestion
from specivo.services.entity_link_refs import PROJECT_KEY_RE, split_project_prefix
from specivo.services.project_keys import resolve_project_keys
from specivo.services.wiki_read_rule import readable_wiki_projects
from specivo.services.wiki_utils import slugify


def _link_target(title: str, slug: str, prefix: str) -> str:
    """Use a readable title when it round-trips through the wiki link parser."""
    if (
        slugify(title) != slug
        or any(char in title for char in "[]|\r\n")
        or (not prefix and split_project_prefix(title))
    ):
        title = slug
    return prefix + title


async def suggest_wiki_links(
    session: AsyncSession, user: User, source_key: str, query: str, limit: int
) -> list[WikiLinkSuggestion]:
    """Read titles from the source wiki, or from the readable wiki named by a typed project prefix."""
    key, colon, title_query = query.strip().partition(":")
    typed_key = key.strip().upper() if colon and PROJECT_KEY_RE.fullmatch(key.strip()) else ""
    projects = await resolve_project_keys(session, [source_key, typed_key])
    readable = await readable_wiki_projects(session, user, {project.id for project in projects.values()})

    source = projects.get(source_key.upper())
    if source is None or source.id not in readable:
        return []
    target = projects.get(typed_key)
    if target is not None and target.id in readable:
        target_id, prefix, term = target.id, f"{target.key}:", title_query.strip()
    else:
        target_id, prefix, term = source.id, "", query.strip()

    stmt = (
        select(WikiPage.title, WikiPage.slug)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(Wiki.project_id == target_id, WikiPage.deleted_at.is_(None))
        .order_by(func.lower(WikiPage.title), WikiPage.id)
        .limit(limit)
    )
    if term:
        stmt = stmt.where(
            or_(WikiPage.title.icontains(term, autoescape=True), WikiPage.slug.icontains(term, autoescape=True))
        )
    return [
        WikiLinkSuggestion(title=title, target=_link_target(title, slug, prefix))
        for title, slug in await session.execute(stmt)
    ]
