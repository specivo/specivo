"""The "on behalf of" guard of issue, comment and wiki writes.

An agent never exceeds the person it acts for (``acting_principal.require``).
The services that write issues (create, update, move, delete), comments,
wiki pages (create, edit, rename, move, protect, delete, restore), recurring
patterns (create, update, delete, skip, override, split) and time entries (a new
entry or timer, ``TimeEntryService.require_can_log``; an edit or a deletion,
``TimeEntryService.update`` and ``delete``) call these helpers, so every entry point
gets the check: REST, MCP, bulk edit, the web pages and the tools built on
the services (a passage's ``create_issue``, the scheduling cascade). Recurring
generation runs a pattern by an agent under the agent's principal
(``acting_principal.as_account``), so ``issue_create`` checks its person there too,
and so do the commit commands of a commit by an agent's address
(``repository_commands``): ``Fixes`` through ``issue_update`` and
``issue_workflow``, the time through ``time_entry_log``.

Only the person is checked here (``check_actor=False``): the actor's own
permission stays the caller's check, as for relations, since callers apply
rules of their own (a recurring pattern's author, ``edit_own_notes``).
Without a principal whose actor is the writer the helpers do nothing: a
browser session, a person's own key, an autonomous agent, a Celery task
(its principal has no actor), the importer
(autonomous) and the repository hook's own writes as ``$git`` keep today's rules.

A refusal is 403 ``on_behalf_of_not_permitted``, the same whether the person
lacks the permission or cannot see an item, audited (throttled) without
naming the item, before the change is written (anything flushed earlier in
the request is rolled back with the refusal).

The workflow binds the person too (:func:`issue_workflow`): a status change
or a field write the person's roles forbid is refused the same way, after
the actor's own workflow check, without the person's allowed statuses.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError, NotFoundError
from specivo.services import acting_principal
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.time_entry import TimeEntry
    from specivo.models.user import User
    from specivo.models.wiki import WikiPage
    from specivo.schemas.issue import IssueUpdate

#: The codes of a workflow refusal (``WorkflowService``): for the person they become ``on_behalf_of_not_permitted``.
_WORKFLOW_CODES = frozenset({"workflow_transition_denied", "workflow_field_required", "workflow_field_readonly"})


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


async def issue_workflow(
    session: AsyncSession, actor: User, issue: Issue, data: IssueUpdate, target_status_id: int
) -> None:
    """Refuse an edit of *issue* the workflow of the person *actor* acts for forbids.

    Runs the transition (when the status changes) and the field rules of
    *target_status_id* with the person's roles; the administrator bypass
    applies only when the person is an administrator. Called after the
    actor's own workflow check, so an agent's own denial keeps its 422. A
    denial for the person is 403 ``on_behalf_of_not_permitted``, audited like
    the other refusals, and never carries the person's allowed statuses.
    No query unless *actor* acts for somebody else.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    from specivo.models.user import User as UserModel

    person = await session.get(UserModel, principal.on_behalf_of_id)
    code = None
    if person is None or person.status != "active" or person.is_system_principal:
        code = acting_principal.CODE_INACTIVE
    elif not await workflow_allows(session, person, issue, data, target_status_id):
        code = acting_principal.CODE_NOT_PERMITTED
    if code is not None:
        await acting_principal.refuse(session, actor, principal, Permission.EDIT_ISSUES, issue.project_id, code)


async def workflow_allows(
    session: AsyncSession, person: User, issue: Issue, data: IssueUpdate, target_status_id: int
) -> bool:
    """Whether *person*'s workflow allows *data* on *issue*, ending in *target_status_id*; audits nothing."""
    from specivo.services.workflow_service import WorkflowService

    workflow = WorkflowService()
    try:
        if target_status_id != issue.status_id:
            await workflow.validate_transition(session, issue, target_status_id, person)
        await workflow.validate_field_rules(session, issue, data, person, target_status_id)
    except AppError as exc:
        if exc.code not in _WORKFLOW_CODES:
            raise
        return False
    return True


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


async def recurring_pattern_write(session: AsyncSession, actor: User, project_id: int) -> None:
    """A create, edit or delete of a recurring pattern of *project_id*, or a skip, override or split of an occurrence.

    The pattern's later generation is checked again, for each run, by the
    generator (``recurring_generation``), since the person may lose access.
    """
    await require_in_project(session, actor, Permission.MANAGE_RECURRING_TASKS, project_id)


async def time_entry_log(session: AsyncSession, user: User, project_id: int, issue_id: int | None) -> None:
    """A new time entry (or a timer) in *project_id*, on *issue_id* when given: the person needs ``log_time``."""
    await require_in_project(session, user, Permission.LOG_TIME, project_id, issue_ids=[issue_id])


async def time_entry_edit(session: AsyncSession, actor: User, entry: TimeEntry) -> None:
    """An edit or a deletion of *entry*: the person must be able to make it themselves.

    The same rule as ``TimeEntryService.can_edit``, for the person: the
    person's own entries and the agent's own need ``log_time`` (or
    ``manage_time_entries``), anybody else's (the person's other agents'
    included) ``manage_time_entries``; an administrator person passes. The
    person must also be able to read the entry as the REST route lets them
    (``TimeEntryService.get_visible``: time entry visibility, and the issue
    unless it is their own entry), except the agent's own entries, which the
    person reads through the issue only (an ``own`` visibility never shows
    another account's entries). Any entry of the agent's account counts as
    its own, also one logged while it worked for somebody else: entries do
    not record the person.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    agents_own = entry.user_id == actor.id
    permission = Permission.MANAGE_TIME_ENTRIES
    if (agents_own or entry.user_id == principal.on_behalf_of_id) and await acting_principal.person_refusal(
        session, actor, permission, entry.project_id
    ) is not None:
        permission = Permission.LOG_TIME
    issue_ids = [entry.issue_id] if agents_own else []
    await require_in_project(session, actor, permission, entry.project_id, issue_ids=issue_ids)
    if not agents_own and not await _person_reads_time_entry(session, principal.on_behalf_of_id, entry.id):
        await acting_principal.refuse(
            session, actor, principal, permission, entry.project_id, acting_principal.CODE_NOT_PERMITTED
        )


async def _person_reads_time_entry(session: AsyncSession, person_id: int | None, entry_id: int) -> bool:
    """Whether the person *person_id* may open time entry *entry_id* (``TimeEntryService.get_visible``)."""
    from specivo.models.user import User as UserModel
    from specivo.services.time_entry_service import TimeEntryService

    person = await session.get(UserModel, person_id) if person_id is not None else None
    if person is None:  # pragma: no cover - require_in_project refused a missing person already
        return False
    try:
        await TimeEntryService().get_visible(session, entry_id, person)
    except NotFoundError:
        return False
    return True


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
