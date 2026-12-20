"""Live branches of a wiki page's navigation tree."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import aliased

from specivo.models.wiki import WikiPage

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class TreePage:
    id: int
    title: str
    slug: str
    parent_id: int | None
    has_children: bool


@dataclass(frozen=True, slots=True)
class WikiSidebar:
    branches: dict[int | None, list[TreePage]]
    expanded_ids: set[int]
    page_count: int
    descendant_count: int
    parent_title: str | None


def _walk(page: WikiPage, *, towards_root: bool) -> Select[int, int | None]:
    """Select the page and its live ancestors or descendants inside its wiki."""
    live = (WikiPage.wiki_id == page.wiki_id, WikiPage.deleted_at.is_(None))
    walk = select(WikiPage.id, WikiPage.parent_id).where(WikiPage.id == page.id, *live).cte(recursive=True)
    condition = WikiPage.id == walk.c.parent_id if towards_root else WikiPage.parent_id == walk.c.id
    walk = walk.union(select(WikiPage.id, WikiPage.parent_id).where(condition, *live))
    return select(walk.c.id, walk.c.parent_id)


async def _pages(session: AsyncSession, wiki_id: int, parent: ColumnElement[bool]) -> list[TreePage]:
    child = aliased(WikiPage)
    has_children = exists(
        select(child.id).where(child.parent_id == WikiPage.id, child.wiki_id == wiki_id, child.deleted_at.is_(None))
    )
    stmt = (
        select(WikiPage.id, WikiPage.title, WikiPage.slug, WikiPage.parent_id, has_children)
        .where(WikiPage.wiki_id == wiki_id, WikiPage.deleted_at.is_(None), parent)
        .order_by(WikiPage.title, WikiPage.id)
    )
    return [TreePage(*row) for row in await session.execute(stmt)]


async def children(session: AsyncSession, page: WikiPage) -> list[TreePage]:
    """The direct children of an already authorized, live page."""
    return await _pages(session, page.wiki_id, WikiPage.parent_id == page.id)


async def sidebar(session: AsyncSession, page: WikiPage, *, count_descendants: bool) -> WikiSidebar:
    """Roots and the branches to the current page, with its direct children."""
    path = {page_id for page_id, _ in await session.execute(_walk(page, towards_root=True))}
    pages = await _pages(session, page.wiki_id, or_(WikiPage.parent_id.is_(None), WikiPage.parent_id.in_(sorted(path))))
    branches: dict[int | None, list[TreePage]] = {}
    for entry in pages:
        branches.setdefault(entry.parent_id, []).append(entry)
    descendant_count = 0
    if count_descendants and page.id in branches:
        descendants = _walk(page, towards_root=False).subquery()
        descendant_count = int(await session.scalar(select(func.count()).select_from(descendants)) or 1) - 1
    parent = next((entry.title for entry in pages if entry.id == page.parent_id), None)
    count = await session.scalar(
        select(func.count())
        .select_from(WikiPage)
        .where(WikiPage.wiki_id == page.wiki_id, WikiPage.deleted_at.is_(None))
    )
    return WikiSidebar(branches, path, int(count or 0), descendant_count, parent)
