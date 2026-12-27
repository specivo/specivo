"""Tag service — per-project tag vocabulary and entity tagging.

Tags are flat, case-insensitively-unique labels scoped to a project, applied
to issues and wiki pages via :class:`specivo.models.tag.TagLink`. Members may
create tags on the fly while applying them; vocabulary curation (rename,
recolor, delete) is gated at the API/MCP layer.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence, Set
from typing import Any, Literal

from sqlalchemy import and_, delete, func, literal, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from specivo.models.project import Project
from specivo.models.tag import Tag, TagLink
from specivo.models.user import User
from specivo.models.wiki import WikiPage
from specivo.schemas.tag import TagCreate, TagUpdate
from specivo.services import agent_write_guard
from specivo.services.permission_service import (
    ModuleAccess,
    Permission,
    check_module_permission,
    check_permission,
    module_access,
)

logger = logging.getLogger(__name__)


TagTarget = Literal["issue", "wiki"]


class TagService:
    """Service layer for Tag operations."""

    # -----------------------------------------------------------------------
    # Permissions on an issue's or wiki page's tags (REST and MCP alike)
    # -----------------------------------------------------------------------

    async def require_read(self, session: AsyncSession, user: User, kind: TagTarget, project: Project) -> None:
        """Raise unless *user* may read the tags of a *kind* target in *project*.

        The caller has already resolved the target with its visibility check;
        a wiki page additionally needs the wiki module and ``view_wiki``.
        """
        if kind == "wiki":
            await self._require_wiki(session, user, project, Permission.VIEW_WIKI, "view wiki pages")

    async def require_write(
        self,
        session: AsyncSession,
        user: User,
        kind: TagTarget,
        project: Project,
        *,
        issue_ids: Sequence[int] = (),
    ) -> None:
        """Raise unless *user* may change the tags of a *kind* target in *project*.

        Tagging is editing: issues need ``edit_issues``, wiki pages the wiki
        module and ``manage_wiki``. Whoever may tag may also create a new tag
        name on the fly, as the tag field and the MCP ``add`` op do. For
        issues, *issue_ids* are the issues tagged: an agent's person must hold
        ``edit_issues`` and see each (``agent_write_guard.issue_tags``). For
        wiki pages the person must hold ``manage_wiki``; the caller checks
        the page itself once it is found (``agent_write_guard.wiki_page_tags``).
        """
        if kind == "wiki":
            await self._require_wiki(session, user, project, Permission.MANAGE_WIKI, "edit wiki pages")
            await agent_write_guard.wiki_page_tags(session, user, project.id, ())
            return
        if not await check_permission(user, project.id, Permission.EDIT_ISSUES, session):
            raise PermissionDeniedError("You do not have permission to edit issues in this project")
        await agent_write_guard.issue_tags(session, user, project.id, issue_ids)

    async def _require_wiki(
        self, session: AsyncSession, user: User, project: Project, permission: Permission, action: str
    ) -> None:
        answer = await module_access(session, user, project.id, permission)
        if answer is ModuleAccess.MODULE_DISABLED:
            raise PermissionDeniedError("Wiki module is not enabled for this project")
        if answer is ModuleAccess.DENIED:
            raise PermissionDeniedError(f"You do not have permission to {action} in this project")

    # -----------------------------------------------------------------------
    # Vocabulary lookups
    # -----------------------------------------------------------------------

    async def get_by_id(self, session: AsyncSession, tag_id: int) -> Tag:
        """Return a Tag by PK; raises NotFoundError if missing."""
        result = await session.execute(select(Tag).where(Tag.id == tag_id))
        tag = result.scalar_one_or_none()
        if tag is None:
            raise NotFoundError(f"Tag {tag_id} not found")
        return tag

    async def get_by_name(self, session: AsyncSession, project_id: int, name: str) -> Tag | None:
        """Case-insensitive lookup of a tag by name within a project."""
        result = await session.execute(
            select(Tag).where(
                Tag.project_id == project_id,
                func.lower(Tag.name) == name.strip().lower(),
            )
        )
        return result.scalar_one_or_none()

    async def list_for_project(self, session: AsyncSession, project_id: int) -> list[Tag]:
        """List tags for a project, ordered case-insensitively by name."""
        stmt = select(Tag).where(Tag.project_id == project_id).order_by(func.lower(Tag.name))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def list_with_usage(self, session: AsyncSession, project_id: int, reader: User) -> list[tuple[Tag, int, int]]:
        """List tags with (issue_count, wiki_count) usage, ordered by name.

        ``wiki_count`` counts wiki pages outside the trash, and is 0 unless
        *reader* may read the project's wiki with its module on (admins too).
        """
        wiki_count: Any = literal(0)
        if await check_module_permission(session, reader, project_id, Permission.VIEW_WIKI):
            live_page = select(WikiPage.id).where(WikiPage.id == TagLink.wiki_page_id, WikiPage.deleted_at.is_(None))
            wiki_count = func.count().filter(and_(TagLink.wiki_page_id.is_not(None), live_page.exists()))
        stmt = (
            select(
                Tag,
                func.count(TagLink.issue_id).label("issue_count"),
                wiki_count.label("wiki_count"),
            )
            .outerjoin(TagLink, TagLink.tag_id == Tag.id)
            .where(Tag.project_id == project_id)
            .group_by(Tag.id)
            .order_by(func.lower(Tag.name))
        )
        rows = (await session.execute(stmt)).all()
        return [(row[0], int(row[1] or 0), int(row[2] or 0)) for row in rows]

    async def search_for_project(
        self,
        session: AsyncSession,
        project_id: int,
        query: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[Tag]:
        """Autocomplete search for tags.

        Empty query returns the first ``limit`` tags ordered by name; a
        non-empty query performs a case-insensitive substring match. Pass
        *offset* to page through the matches.
        """
        stmt = select(Tag).where(Tag.project_id == project_id)
        q = (query or "").strip()
        if q:
            stmt = stmt.where(Tag.name.ilike(f"%{q}%"))
        stmt = stmt.order_by(func.lower(Tag.name), Tag.id).offset(offset).limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def search_across_projects(
        self,
        session: AsyncSession,
        user: User,
        query: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Autocomplete tag names across every project the *user* can access.

        Deduplicated case-insensitively by name (one row per distinct lowercased
        name). A project's tags are offered when ``require_project_access``
        admits *user* to it (``ProjectService.accessible_projects_clause``).
        Returns ``[{id, name, color}]`` ordered by name.
        """
        from specivo.services.project_service import ProjectService

        stmt = select(Tag)
        accessible = await ProjectService().accessible_projects_clause(session, user)
        if accessible is not None:
            stmt = stmt.where(Tag.project_id.in_(select(Project.id).where(accessible)))
        q = (query or "").strip()
        if q:
            stmt = stmt.where(Tag.name.ilike(f"%{q}%"))
        # DISTINCT ON (lower(name)) collapses the same name across projects; the
        # leading ORDER BY lower(name) is required for DISTINCT ON.
        stmt = stmt.ext(distinct_on(func.lower(Tag.name))).order_by(func.lower(Tag.name), Tag.id).limit(limit)
        result = await session.execute(stmt)
        return [{"id": t.id, "name": t.name, "color": t.color} for t in result.scalars().all()]

    # -----------------------------------------------------------------------
    # Vocabulary CRUD
    # -----------------------------------------------------------------------

    async def create(self, session: AsyncSession, project: Project, data: TagCreate) -> Tag:
        """Create a tag for *project*; raises ConflictError on duplicate name."""
        name = data.name.strip()
        existing = await self.get_by_name(session, project.id, name)
        if existing is not None:
            raise ConflictError(message=f"A tag named '{name}' already exists in this project")
        tag = Tag(project_id=project.id, name=name, color=data.color)
        session.add(tag)
        await session.flush()
        return tag

    async def get_or_create(
        self,
        session: AsyncSession,
        project_id: int,
        name: str,
        user: User,
        color: str | None = None,
    ) -> tuple[Tag, bool]:
        """Return ``(tag, created)`` for *name*, creating it if absent."""
        name = name.strip()
        if not name:
            raise ConflictError(message="Tag name must not be empty")
        existing = await self.get_by_name(session, project_id, name)
        if existing is not None:
            return existing, False
        tag = Tag(project_id=project_id, name=name, color=color, created_by_id=user.id)
        session.add(tag)
        await session.flush()
        return tag, True

    async def update(self, session: AsyncSession, tag: Tag, data: TagUpdate) -> Tag:
        """Apply a partial update (rename / recolor) to *tag*."""
        if data.name is not None:
            new_name = data.name.strip()
            clash = await self.get_by_name(session, tag.project_id, new_name)
            if clash is not None and clash.id != tag.id:
                raise ConflictError(message=f"A tag named '{new_name}' already exists in this project")
            tag.name = new_name
        if "color" in data.model_fields_set:
            tag.color = data.color
        session.add(tag)
        await session.flush()
        return tag

    async def delete(self, session: AsyncSession, tag: Tag) -> None:
        """Delete *tag*; CASCADE removes all its links."""
        await session.delete(tag)
        await session.flush()

    # -----------------------------------------------------------------------
    # Entity tagging — issues
    # -----------------------------------------------------------------------

    async def tags_for_issue(self, session: AsyncSession, issue_id: int) -> list[Tag]:
        stmt = (
            select(Tag)
            .join(TagLink, TagLink.tag_id == Tag.id)
            .where(TagLink.issue_id == issue_id)
            .order_by(func.lower(Tag.name))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def tags_for_issues(self, session: AsyncSession, issue_ids: list[int]) -> dict[int, list[Tag]]:
        """Return ``{issue_id: [Tag, ...]}`` for many issues in a single query.

        Every id in *issue_ids* is present in the result, mapped to an empty
        list when the issue has no tags. Tags are ordered case-insensitively
        by name, matching :meth:`tags_for_issue`. An empty *issue_ids* returns
        an empty mapping without touching the database.
        """
        grouped: dict[int, list[Tag]] = {issue_id: [] for issue_id in issue_ids}
        if not issue_ids:
            return grouped
        stmt = (
            select(TagLink.issue_id, Tag)
            .join(Tag, TagLink.tag_id == Tag.id)
            .where(TagLink.issue_id.in_(issue_ids))
            .order_by(func.lower(Tag.name))
        )
        for row in (await session.execute(stmt)).all():
            issue_id, tag = row[0], row[1]
            if issue_id is not None:
                grouped.setdefault(issue_id, []).append(tag)
        return grouped

    async def add_to_issue(
        self, session: AsyncSession, project: Project, issue_id: int, name: str, user: User
    ) -> tuple[Tag, bool]:
        """Apply tag *name* to an issue (idempotent). Returns ``(tag, link_created)``."""
        tag, _ = await self.get_or_create(session, project.id, name, user)
        existing = await session.execute(
            select(TagLink.id).where(TagLink.tag_id == tag.id, TagLink.issue_id == issue_id)
        )
        if existing.scalar_one_or_none() is not None:
            return tag, False
        session.add(TagLink(tag_id=tag.id, issue_id=issue_id, created_by_id=user.id))
        await session.flush()
        return tag, True

    async def remove_from_issue(self, session: AsyncSession, issue_id: int, tag_id: int) -> bool:
        """Detach a tag from an issue. Returns True if a link was removed."""
        result = await session.execute(select(TagLink).where(TagLink.tag_id == tag_id, TagLink.issue_id == issue_id))
        link = result.scalar_one_or_none()
        if link is None:
            return False
        await session.delete(link)
        await session.flush()
        return True

    async def set_issue_tags(
        self, session: AsyncSession, project: Project, issue_id: int, names: list[str], user: User
    ) -> dict[str, list[str]]:
        """Replace the full tag set on an issue. Returns ``{added, removed}`` names."""
        current = await self.tags_for_issue(session, issue_id)
        current_by_lower = {t.name.lower(): t for t in current}
        target_lowers: dict[str, str] = {}
        for raw in names:
            n = raw.strip()
            if n:
                target_lowers.setdefault(n.lower(), n)

        added: list[str] = []
        removed: list[str] = []

        for lower, original in target_lowers.items():
            if lower not in current_by_lower:
                tag, _ = await self.add_to_issue(session, project, issue_id, original, user)
                added.append(tag.name)

        for lower, tag in current_by_lower.items():
            if lower not in target_lowers:
                await self.remove_from_issue(session, issue_id, tag.id)
                removed.append(tag.name)

        return {"added": added, "removed": removed}

    async def change_issue_tags(
        self, session: AsyncSession, project: Project, issue_id: int, add: Set[int], remove: Set[int], user: User
    ) -> None:
        """Add and remove tags of an issue by id. Only tags of *project* are added; none is created."""
        if add:
            chosen = select(Tag.id, literal(issue_id), literal(user.id)).where(
                Tag.project_id == project.id, Tag.id.in_(add)
            )
            await session.execute(
                pg_insert(TagLink)
                .from_select(["tag_id", "issue_id", "created_by_id"], chosen)
                .on_conflict_do_nothing(constraint="uq_tag_links_tag_issue")
            )
        if remove:
            await session.execute(delete(TagLink).where(TagLink.issue_id == issue_id, TagLink.tag_id.in_(remove)))

    async def bulk_add_to_issues(
        self, session: AsyncSession, project: Project, issue_ids: list[int], name: str, user: User
    ) -> int:
        """Apply tag *name* to many issues. Returns the number of new links."""
        if not issue_ids:
            return 0
        tag, _ = await self.get_or_create(session, project.id, name, user)
        existing = await session.execute(
            select(TagLink.issue_id).where(TagLink.tag_id == tag.id, TagLink.issue_id.in_(issue_ids))
        )
        already = {row[0] for row in existing.all()}
        created = 0
        for issue_id in issue_ids:
            if issue_id not in already:
                session.add(TagLink(tag_id=tag.id, issue_id=issue_id, created_by_id=user.id))
                created += 1
        await session.flush()
        return created

    async def bulk_remove_from_issues(self, session: AsyncSession, issue_ids: list[int], tag_id: int) -> int:
        """Detach a tag from many issues. Returns the number of removed links."""
        if not issue_ids:
            return 0
        result = await session.execute(select(TagLink).where(TagLink.tag_id == tag_id, TagLink.issue_id.in_(issue_ids)))
        links = list(result.scalars().all())
        for link in links:
            await session.delete(link)
        await session.flush()
        return len(links)

    # -----------------------------------------------------------------------
    # Entity tagging — wiki pages
    # -----------------------------------------------------------------------

    async def tags_for_wiki_page(self, session: AsyncSession, page_id: int) -> list[Tag]:
        stmt = (
            select(Tag)
            .join(TagLink, TagLink.tag_id == Tag.id)
            .where(TagLink.wiki_page_id == page_id)
            .order_by(func.lower(Tag.name))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def add_to_wiki_page(
        self, session: AsyncSession, project: Project, page_id: int, name: str, user: User
    ) -> tuple[Tag, bool]:
        """Apply tag *name* to a wiki page (idempotent)."""
        tag, _ = await self.get_or_create(session, project.id, name, user)
        existing = await session.execute(
            select(TagLink.id).where(TagLink.tag_id == tag.id, TagLink.wiki_page_id == page_id)
        )
        if existing.scalar_one_or_none() is not None:
            return tag, False
        session.add(TagLink(tag_id=tag.id, wiki_page_id=page_id, created_by_id=user.id))
        await session.flush()
        return tag, True

    async def remove_from_wiki_page(self, session: AsyncSession, page_id: int, tag_id: int) -> bool:
        result = await session.execute(select(TagLink).where(TagLink.tag_id == tag_id, TagLink.wiki_page_id == page_id))
        link = result.scalar_one_or_none()
        if link is None:
            return False
        await session.delete(link)
        await session.flush()
        return True

    async def set_wiki_page_tags(
        self, session: AsyncSession, project: Project, page_id: int, names: list[str], user: User
    ) -> dict[str, list[str]]:
        """Replace the full tag set on a wiki page. Returns ``{added, removed}`` names."""
        current = await self.tags_for_wiki_page(session, page_id)
        current_by_lower = {t.name.lower(): t for t in current}
        target_lowers: dict[str, str] = {}
        for raw in names:
            n = raw.strip()
            if n:
                target_lowers.setdefault(n.lower(), n)

        added: list[str] = []
        removed: list[str] = []

        for lower, original in target_lowers.items():
            if lower not in current_by_lower:
                tag, _ = await self.add_to_wiki_page(session, project, page_id, original, user)
                added.append(tag.name)

        for lower, tag in current_by_lower.items():
            if lower not in target_lowers:
                await self.remove_from_wiki_page(session, page_id, tag.id)
                removed.append(tag.name)

        return {"added": added, "removed": removed}
