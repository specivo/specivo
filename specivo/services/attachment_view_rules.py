"""Who may open the files of a container: the per-container rules behind ``AttachmentService.can_view_container``.

Each rule binds administrators as well; a container type without one is
open to a global administrator only (``can_view_container``). The anonymous
user is refused before any rule runs.

- ``Issue``: the issue is visible (``project_visible_issues_clause``, which
  binds administrators to the issue tracking module too).
- ``Journal``: a wiki comment's files follow the wiki rule; an issue
  comment's follow its issue, a private note's are for administrators only.
- ``WikiPage``: the wiki rule, ``wiki_read_rule`` (the page is live and its
  wiki readable; a wiki comment's file for administrators only), the rule the
  link graph and the ref check apply too.
- ``Meeting`` (a recording): never; it has its own routes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.attachment import MEETING_CONTAINER
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.wiki_read_rule import COMMENT_CONTAINER, PAGE_CONTAINER, readable_wiki_containers


async def can_view_wiki_files(session: AsyncSession, user: User, container_type: str, container_id: int) -> bool:
    """A wiki page's or a wiki comment's files: ``wiki_read_rule`` (live page, readable wiki; binds admins too)."""
    key = (container_type, container_id)
    return key in await readable_wiki_containers(session, user, [key])


async def _can_view_wiki_page_files(session: AsyncSession, user: User, page_id: int) -> bool:
    return await can_view_wiki_files(session, user, PAGE_CONTAINER, page_id)


async def _can_view_issue_files(session: AsyncSession, user: User, issue_id: int) -> bool:
    """The issue is visible to *user* (``project_visible_issues_clause``, which binds admins to the module too)."""
    from specivo.services.issue_service import IssueService

    project_id = await session.scalar(select(Issue.project_id).where(Issue.id == issue_id))
    project = await session.get(Project, project_id) if project_id is not None else None
    if project is None:
        return False
    visibility = await IssueService().project_visible_issues_clause(session, user, project)
    stmt = select(Issue.id).where(Issue.id == issue_id)
    if visibility is not None:
        stmt = stmt.where(visibility)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def _can_view_comment_files(session: AsyncSession, user: User, journal_id: int) -> bool:
    """A wiki comment's files by the wiki rule; an issue comment's follow the issue, a private note's for admins."""
    row = (
        await session.execute(select(Journal.issue_id, Journal.is_private).where(Journal.id == journal_id))
    ).one_or_none()
    if row is None:
        return False
    if row.issue_id is None:
        return await can_view_wiki_files(session, user, COMMENT_CONTAINER, journal_id)
    if row.is_private and not acts_as_admin(user):
        return False
    return await _can_view_issue_files(session, user, row.issue_id)


async def _meeting_media_never(session: AsyncSession, user: User, meeting_id: int) -> bool:
    """A meeting's recording is never opened through the generic attachment routes (``can_view_container``)."""
    del session, user, meeting_id
    return False


#: Containers whose files follow a rule of their own, which binds administrators as well.
VIEW_RULES: dict[str, Callable[[AsyncSession, User, int], Awaitable[bool]]] = {
    "Issue": _can_view_issue_files,
    "Journal": _can_view_comment_files,
    "WikiPage": _can_view_wiki_page_files,
    MEETING_CONTAINER: _meeting_media_never,
}


async def issue_comment_parents(session: AsyncSession, journal_ids: set[int]) -> dict[int, tuple[int, int, bool]]:
    """``journal id -> (issue id, project id, is private)`` of the issue comments among *journal_ids*."""
    if not journal_ids:
        return {}
    rows = await session.execute(
        select(Journal.id, Journal.issue_id, Journal.project_id, Journal.is_private).where(
            id_in(Journal.id, journal_ids), Journal.issue_id.is_not(None)
        )
    )
    return {
        jid: (issue_id, project_id, bool(is_private))
        for jid, issue_id, project_id, is_private in rows
        if issue_id is not None
    }


__all__ = ["VIEW_RULES", "can_view_wiki_files", "issue_comment_parents"]
