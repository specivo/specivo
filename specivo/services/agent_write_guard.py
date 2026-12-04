"""The "on behalf of" guard of issue, comment and wiki writes.

An agent never exceeds the person it acts for (``acting_principal.require``).
The services that write issues (create, update, move, delete), comments and
wiki pages (create, edit, rename, move, protect, delete, restore) call these helpers, so every entry point
gets the check: REST, MCP, bulk edit, the web pages and the tools built on
the services (a passage's ``create_issue``, the scheduling cascade).

Only the person is checked here (``check_actor=False``): the actor's own
permission stays the caller's check, as for relations, since callers apply
rules of their own (a recurring pattern's author, ``edit_own_notes``).
Without a principal whose actor is the writer the helpers do nothing: a
browser session, a person's own key, an autonomous agent, a Celery task
(its principal has no actor: recurring generation included), the importer
(autonomous) and repository hooks keep today's rules.

A refusal is 403 ``on_behalf_of_not_permitted``, the same whether the person
lacks the permission or cannot see an item, audited (throttled) without
naming the item, before the change is written (anything flushed earlier in
the request is rolled back with the refusal).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from specivo.core.exceptions import NotFoundError
from specivo.services import acting_principal
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.user import User
    from specivo.models.wiki import WikiPage


async def require_in_project(
    session: AsyncSession,
    actor: User,
    permission: Permission,
    project_id: int,
    *,
    issue_ids: Iterable[int | None] = (),
    wiki_page_ids: Iterable[int | None] = (),
) -> None:
    """Refuse *actor*'s write in *project_id* when its person lacks *permission* or cannot see an item.

    *issue_ids* and *wiki_page_ids* are the issues and pages the write
    touches; None entries (an optional parent) are skipped.
    """
    if not _acts_for_someone_else(actor):
        return
    items: list[acting_principal.Item] = [("issue", i) for i in issue_ids if i is not None]
    items += [("wiki_page", p) for p in wiki_page_ids if p is not None]
    await acting_principal.require(session, actor, permission, project_id, items, check_actor=False)


async def issue_create(session: AsyncSession, author: User, project_id: int, parent_id: int | None) -> None:
    """A new issue in *project_id*, under *parent_id* when given."""
    await require_in_project(session, author, Permission.ADD_ISSUES, project_id, issue_ids=[parent_id])


async def issue_update(session: AsyncSession, user: User, issue: Issue, new_parent_id: int | None) -> None:
    """An edit of *issue*, moving it under *new_parent_id* when given (0 or None: no new parent)."""
    await require_in_project(
        session, user, Permission.EDIT_ISSUES, issue.project_id, issue_ids=[issue.id, new_parent_id or None]
    )


async def issue_move(session: AsyncSession, user: User, issue: Issue, target_project_id: int) -> None:
    """A move of *issue* to *target_project_id*: edit it where it is, add it where it goes."""
    await require_in_project(session, user, Permission.EDIT_ISSUES, issue.project_id, issue_ids=[issue.id])
    await require_in_project(session, user, Permission.ADD_ISSUES, target_project_id)


async def issue_delete(session: AsyncSession, actor: User, issue: Issue) -> None:
    """A deletion of *issue*."""
    await require_in_project(session, actor, Permission.DELETE_ISSUES, issue.project_id, issue_ids=[issue.id])


async def comment_add(session: AsyncSession, user: User, issue: Issue) -> None:
    """A new comment on *issue*."""
    await require_in_project(session, user, Permission.ADD_ISSUE_NOTES, issue.project_id, issue_ids=[issue.id])


async def wiki_page_create(session: AsyncSession, author: User, project_id: int, parent_id: int | None) -> None:
    """A new wiki page in *project_id*, under the page *parent_id* when given."""
    await require_in_project(session, author, Permission.MANAGE_WIKI, project_id, wiki_page_ids=[parent_id])


async def wiki_page_write(
    session: AsyncSession, user: User, permission: Permission, page: WikiPage, *, new_parent_id: int | None = None
) -> None:
    """A write on *page* needing *permission*.

    ``MANAGE_WIKI`` to edit, rename, move or protect it, ``DELETE_WIKI_PAGES``
    to delete it. A move under *new_parent_id* needs the person to see that
    page too.
    """
    if not _acts_for_someone_else(user):
        return
    from specivo.models.wiki import Wiki

    wiki = await session.get(Wiki, page.wiki_id)
    if wiki is None:  # pragma: no cover - a page always has its wiki; fail closed all the same
        raise NotFoundError("Wiki page not found")
    await require_in_project(session, user, permission, wiki.project_id, wiki_page_ids=[page.id, new_parent_id])


async def wiki_page_restore(session: AsyncSession, user: User, project_id: int) -> None:
    """A restore of a deleted page of *project_id*'s wiki (the page itself is in the trash: only the permission)."""
    await require_in_project(session, user, Permission.DELETE_WIKI_PAGES, project_id)


def _acts_for_someone_else(actor: User) -> bool:
    """Whether *actor* is the current principal's actor working for somebody else (else nothing to check)."""
    principal = acting_principal.principal_for(actor.id)
    return principal is not None and principal.acts_for_someone_else
