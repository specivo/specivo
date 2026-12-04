"""The "on behalf of" guard of issue, comment and wiki writes and of a project's setup.

An agent never exceeds the person it acts for (``acting_principal.require``).
The services that write issues (create, update, move, delete), comments,
wiki pages (create, edit, rename, move, protect, delete, restore), recurring
patterns (create, update, delete, skip, override, split), time entries (a new
entry or timer, ``TimeEntryService.require_can_log``; an edit or a deletion,
``TimeEntryService.update`` and ``delete``), AI usage entries (an edit, an
exclusion, an inclusion or a deletion, ``AiUsageService.update``,
``set_excluded`` and ``delete``, :func:`ai_usage_edit`; a move, :func:`ai_usage_move`; new usage,
``AiUsageService.require_can_log``, :func:`ai_usage_log`) and the writes around an issue
(comment edits and thread resolution, ``CommentService``; reactions,
``ReactionService``; watching, ``WatcherService``; files,
``attachment_rights``; tags, ``TagService.require_write``; development
links, ``repository_activity.detach_item``; wiki page tags, :func:`wiki_page_tags`)
call these helpers, so every entry point
gets the check: REST, MCP, bulk edit, the web pages and the tools built on
the services (a passage's ``create_issue``, the scheduling cascade). An
issue's privacy flag set other than its tracker's default, on a new issue or
a recurring pattern, or changed on an issue, takes the person's
``set_issues_private`` (:func:`issue_privacy`). An assignee is judged for the
person by the assignee rule itself (``issue_assignees``, through
``nameable_users.viewers``), on every path. Recurring
generation runs a pattern by an agent under the agent's principal
(``acting_principal.as_account``), so ``issue_create`` checks its person there too,
and so do the commit commands of a commit by an agent's address
(``repository_commands``): ``Fixes`` through ``issue_update`` and
``issue_workflow``, the time through ``time_entry_log``.

A project's setup (versions, sprints, the tag vocabulary, metadata schemas,
the project's settings, modules and members, outgoing webhooks, repository
integrations and the ``$git`` role choice, billing rates, metadata presets,
the search language and reindex, a concept extraction run and a link graph
rebuild) is checked where the actor's own permission is, in the REST helpers
and the MCP tools (:func:`project_setup_write`, :func:`managed_project`),
since those service methods take no actor.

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

A write whose actor rule is more than one permission (edit a comment:
``edit_notes``, or ``edit_own_notes`` on one's own) runs that same rule for
the person (:func:`require_person_rule`). What the agent wrote counts as the
person's own there (``own_ids``): a comment only when it was written for
that person (it records them), an issue or a file whoever the agent worked
for (they do not record the person), as for time entries.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError
from specivo.services import acting_principal
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.ai_usage_entry import AiUsageEntry
    from specivo.models.attachment import Attachment
    from specivo.models.issue import Issue
    from specivo.models.journal import Journal
    from specivo.models.project import Project
    from specivo.models.time_entry import TimeEntry
    from specivo.models.user import User
    from specivo.models.wiki import WikiPage
    from specivo.schemas.issue import IssueUpdate

#: The codes of a workflow refusal (``WorkflowService``): for the person they become ``on_behalf_of_not_permitted``.
_WORKFLOW_CODES = frozenset({"workflow_transition_denied", "workflow_field_required", "workflow_field_readonly"})

#: A rule a write holds its actor to, asked for the person an agent works for (see :func:`require_person_rule`).
PersonRule = Callable[["User"], Awaitable[bool]]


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


async def require_person_rule(
    session: AsyncSession,
    actor: User,
    permission: Permission,
    project_id: int | None,
    rule: PersonRule,
    *,
    issue_ids: Iterable[int | None] = (),
) -> None:
    """Refuse *actor*'s write when its person fails *rule*, or cannot see an issue of *issue_ids*.

    For writes whose actor rule is more than one permission: *rule* is that
    rule, asked for the person. *permission* names the write in the audit
    row. The person must be active (else ``on_behalf_of_inactive``); seeing
    an issue takes ``view_issues`` and the issue visibility. *project_id* is
    None for a write outside any project (then *issue_ids* must be empty).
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
    elif not await _sees_issues(session, person, project_id, issue_ids) or not await rule(person):
        code = acting_principal.CODE_NOT_PERMITTED
    if code is not None:
        await acting_principal.refuse(session, actor, principal, permission, project_id, code)


async def _sees_issues(
    session: AsyncSession, person: User, project_id: int | None, issue_ids: Iterable[int | None]
) -> bool:
    from specivo.services.permission_service import check_permission

    items: list[acting_principal.Item] = [("issue", i) for i in issue_ids if i is not None]
    if not items:
        return True
    if project_id is None:  # pragma: no cover - an issue always has a project; fail closed all the same
        return False
    return await check_permission(
        person, project_id, Permission.VIEW_ISSUES, session
    ) and await acting_principal.sees_all(session, person, items)


async def issue_create(session: AsyncSession, author: User, project_id: int, parent_id: int | None) -> None:
    """A new issue in *project_id*, under *parent_id* when given."""
    await require_in_project(session, author, Permission.ADD_ISSUES, project_id, issue_ids=[parent_id])


async def issue_update(session: AsyncSession, user: User, issue: Issue, new_parent_id: int | None) -> None:
    """An edit of *issue*, moving it under *new_parent_id* when given (0 or None: no new parent)."""
    await require_in_project(
        session, user, Permission.EDIT_ISSUES, issue.project_id, issue_ids=[issue.id, new_parent_id or None]
    )


async def issue_privacy(session: AsyncSession, actor: User, project_id: int) -> None:
    """An issue's privacy flag set by *actor* in *project_id*: the person needs ``set_issues_private``.

    Called where the actor's own ``set_issues_private`` is checked: a new
    issue or a saved recurring pattern whose privacy differs from its
    tracker's default (``issue_privacy.resolve``), and a change of
    an issue's flag (``issue_privacy.check_change``). The recurring generator asks
    the same of a pattern's person before each run (``recurring_generation``),
    so a person who lost the permission stops the series' private issues.
    """
    await require_in_project(session, actor, Permission.SET_ISSUES_PRIVATE, project_id)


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

    async def allows(person: User) -> bool:
        return await workflow_allows(session, person, issue, data, target_status_id)

    await require_person_rule(session, actor, Permission.EDIT_ISSUES, issue.project_id, allows)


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


async def comment_edit(
    session: AsyncSession, actor: User, issue: Issue, journal: Journal, *, adds_files: bool = False
) -> None:
    """An edit of comment *journal* on *issue* (its text, its files): ``CommentService.can_edit``, for the person.

    ``edit_notes``, or ``edit_own_notes`` on the person's own comment or one
    the agent wrote for them (:func:`_comment_owners`); the person must see
    the issue and be able to read the comment. Files added (*adds_files*) to a private note take an administrator
    person, as for the actor (``CommentService.can_add_files``).
    """

    async def may_edit(person: User) -> bool:
        from specivo.services.attachment_service import AttachmentService
        from specivo.services.comment_service import CommentService

        if adds_files and not CommentService.can_add_files(person, journal):
            return False
        files = AttachmentService()
        return await _reads_comment(session, actor, person, journal) and await files.can_attach_to_container(
            session, person, "Journal", journal.id, own_ids=_comment_owners(actor, person, journal)
        )

    await require_person_rule(session, actor, Permission.EDIT_NOTES, issue.project_id, may_edit, issue_ids=[issue.id])


async def comment_resolve(session: AsyncSession, actor: User, issue: Issue, journal: Journal) -> None:
    """A resolve or unresolve of the thread of *journal* on *issue*: ``CommentService.can_resolve``, for the person.

    The person (or the agent, whoever it worked for: the authorship rights
    here do not read ``Issue.on_behalf_of_id``, which only decides who sees
    the issue) is the issue's author or assignee, or the person holds
    ``edit_issues``; the person must see the issue and be able to read the
    comment.
    """

    async def may_resolve(person: User) -> bool:
        from specivo.services.comment_service import CommentService

        return await _reads_comment(session, actor, person, journal) and await CommentService.can_resolve(
            session, person, issue, own_ids=(actor.id,)
        )

    await require_person_rule(
        session, actor, Permission.EDIT_ISSUES, issue.project_id, may_resolve, issue_ids=[issue.id]
    )


async def reaction(session: AsyncSession, actor_id: int, journal_id: int) -> None:
    """A reaction added, removed or toggled by *actor_id* on comment *journal_id*.

    The actor's rule: it sees the issue and may read the comment. The same
    for the person.
    """
    principal = acting_principal.principal_for(actor_id)
    if principal is None or not principal.acts_for_someone_else:
        return
    from specivo.models.journal import Journal as JournalModel
    from specivo.models.user import User as UserModel

    actor = await session.get(UserModel, actor_id)
    journal = await session.get(JournalModel, journal_id)
    if actor is None or journal is None or journal.issue_id is None:
        raise NotFoundError(f"Journal {journal_id} not found")

    async def reads(person: User) -> bool:
        return await _reads_comment(session, actor, person, journal)

    await require_person_rule(
        session, actor, Permission.VIEW_ISSUES, journal.project_id, reads, issue_ids=[journal.issue_id]
    )


async def _reads_comment(session: AsyncSession, actor: User, person: User, journal: Journal) -> bool:
    """Whether *person* may read *journal* (``JournalService.get_readable``); the agent's own comment counts as theirs.

    A private note takes ``view_private_notes`` unless it is the person's own;
    one the agent wrote for them counts as theirs too (the issue itself is
    checked by the caller).
    """
    if journal.issue_id is None:
        return False
    if _comment_owners(actor, person, journal):
        return True
    from specivo.services.journal_service import JournalService

    try:
        await JournalService().get_readable(session, journal.id, journal.issue_id, person)
    except NotFoundError:
        return False
    return True


def _comment_owners(actor: User, person: User, journal: Journal) -> tuple[int, ...]:
    """``(actor.id,)`` when the agent wrote *journal* for *person*, else nothing.

    A comment records whom it was written for (``on_behalf_of_id``), so a
    comment the agent wrote while it worked for somebody else, or for
    nobody, never becomes its current person's own after a reassignment.
    """
    return (actor.id,) if journal.user_id == actor.id and journal.on_behalf_of_id == person.id else ()


async def issue_watch(session: AsyncSession, actor: User, issue: Issue) -> None:
    """*actor* starts or stops watching *issue*: the person must see it.

    Only the caller subscribes itself (the REST route takes no other user),
    so the watched user is the agent, which the actor rule does not check
    either; an endpoint that adds somebody else would have to check that the
    person may list them (``visible_users_clause``).
    """
    await require_in_project(session, actor, Permission.VIEW_ISSUES, issue.project_id, issue_ids=[issue.id])


#: The permission an audit row names for a file write, by the container's type.
_FILE_PERMISSIONS = {
    "Issue": Permission.EDIT_ISSUES,
    "Journal": Permission.EDIT_NOTES,
    "WikiPage": Permission.MANAGE_WIKI,
}


async def attachment_add(session: AsyncSession, actor: User, container_type: str, container_id: int) -> None:
    """A new file on a container: the person may open it and add files to it.

    ``AttachmentService.can_view_container`` and ``can_attach_to_container``,
    for the person, with the agent's issues and comments counted as theirs.
    """

    async def may_attach(person: User) -> bool:
        from specivo.services.attachment_service import AttachmentService

        files = AttachmentService()
        own_ids = await _file_owners(session, actor, person, container_type, container_id)
        return await files.can_view_container(
            session, person, container_type, container_id
        ) and await files.can_attach_to_container(session, person, container_type, container_id, own_ids=own_ids)

    await _file_write(session, actor, container_type, container_id, may_attach)


async def attachment_change(
    session: AsyncSession, actor: User, attachment: Attachment, *, container_seen: bool = False
) -> None:
    """A deletion of *attachment*, or a change of its description: the person may open and change it.

    ``AttachmentService.can_change_attachment`` for the person: their own
    file and the agent's need the right to add files to the container,
    anybody else's the right to manage them. *container_seen*: the caller
    checked that the person reads the container (a comment being edited).
    """

    async def may_change(person: User) -> bool:
        from specivo.services.attachment_service import AttachmentService

        files = AttachmentService()
        ctype, cid = attachment.container_type, attachment.container_id
        if not container_seen and not await files.can_view_container(session, person, ctype, cid):
            return False
        own_ids = await _file_owners(session, actor, person, ctype, cid)
        return await files.can_change_attachment(session, person, attachment, own_ids=own_ids)

    await _file_write(session, actor, attachment.container_type, attachment.container_id, may_change)


async def _file_owners(
    session: AsyncSession, actor: User, person: User, container_type: str, container_id: int
) -> tuple[int, ...]:
    """Whose issues, comments and files count as *person*'s own for a file write: the agent's, as a rule.

    On a comment, only when the agent wrote it for *person* (:func:`_comment_owners`).
    Files do not record the person, and the authorship rights here do not read
    ``Issue.on_behalf_of_id`` (it only decides who sees the issue), so there
    the agent's own count whoever it worked for, as time entries do.
    """
    if container_type != "Journal":
        return (actor.id,)
    from specivo.models.journal import Journal as JournalModel

    journal = await session.get(JournalModel, container_id)
    return () if journal is None else _comment_owners(actor, person, journal)


async def _file_write(
    session: AsyncSession, actor: User, container_type: str, container_id: int, rule: PersonRule
) -> None:
    if not _acts_for_someone_else(actor):
        return
    from specivo.services.embedding_service import resolve_attachment_project_id

    project_id = await resolve_attachment_project_id(session, container_type, container_id)
    if project_id is None:
        raise NotFoundError(f"{container_type} {container_id} not found")
    permission = _FILE_PERMISSIONS.get(container_type, Permission.EDIT_ISSUES)
    await require_person_rule(session, actor, permission, project_id, rule)


async def issue_tags(session: AsyncSession, actor: User, project_id: int, issue_ids: Iterable[int]) -> None:
    """A change of the tags of *issue_ids* in *project_id*: the person edits them (``edit_issues``) and sees each."""
    await require_in_project(session, actor, Permission.EDIT_ISSUES, project_id, issue_ids=issue_ids)


async def development_link_detach(session: AsyncSession, actor: User, issue: Issue, target: Issue | None) -> None:
    """A commit or pull request detached from *issue*, and moved to *target* when given: the person edits both."""
    await require_in_project(session, actor, Permission.EDIT_ISSUES, issue.project_id, issue_ids=[issue.id])
    if target is not None:
        await require_in_project(session, actor, Permission.EDIT_ISSUES, target.project_id, issue_ids=[target.id])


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


async def ai_usage_edit(session: AsyncSession, actor: User, entry: AiUsageEntry) -> None:
    """An edit, an exclusion, an inclusion or a deletion of AI usage *entry*: the person must be able to make it.

    The person's own entries and the agent's own need the person's right to
    report usage (``log_ai_usage``, or ``manage_ai_usage``), anybody else's
    (the person's other agents' included) ``manage_ai_usage``; an
    administrator person passes. The person must see the entry's issue, and
    read the entry as the REST route lets them (``AiUsageService.get_visible``),
    except the agent's own entries, which the person reads through the issue
    only (an ``own`` AI usage visibility never shows another account's
    entries). Any entry in the agent's name counts as its own, also one
    logged while it worked for somebody else. An unassigned entry (no
    project) is the person's own or the agent's, or else needs an
    administrator person, as for the actor (``AiUsageService.can_edit``).

    Deliberately stricter than ``can_edit`` for the person's own entries,
    which a person may change without any permission and whatever the issue:
    an agent needs the person's ``log_ai_usage`` there and the issue seen.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    agents_own = entry.user_id == actor.id
    owns = agents_own or entry.user_id == principal.on_behalf_of_id
    if entry.project_id is None:
        await _unassigned_ai_usage_edit(session, actor, entry, agents_own=agents_own, owns=owns)
        return
    permission = Permission.MANAGE_AI_USAGE
    if owns and await acting_principal.person_refusal(session, actor, permission, entry.project_id) is not None:
        permission = Permission.LOG_AI_USAGE
    await require_in_project(session, actor, permission, entry.project_id, issue_ids=[entry.issue_id])
    if not agents_own and not await _person_reads_ai_usage(session, principal.on_behalf_of_id, entry.id):
        await acting_principal.refuse(
            session, actor, principal, permission, entry.project_id, acting_principal.CODE_NOT_PERMITTED
        )


async def ai_usage_log(
    session: AsyncSession,
    actor: User,
    target: User,
    project_id: int | None,
    issue_id: int | None,
    *,
    audit: bool = True,
) -> None:
    """New AI usage in *target*'s name in *project_id* (None: unassigned), on *issue_id* when given.

    Run at the end of ``AiUsageService.require_can_log``, after the actor's
    own rule, so every path that logs usage gets it: REST create (a
    project's route and ``/my/ai-usage/``), ``specivo_log_ai_usage``,
    ``create_for``, the reporter ingest (``upsert`` and ``_replace``: a new
    bucket, a replay of a stored one and a re-attribution), the agent
    activity ingest, and a move of an entry to another project or out of
    any (``ai_usage_move`` leaves those to this check).

    The person's own usage and the agent's own need the person's
    ``log_ai_usage`` there, anybody else's (the person's other agents'
    included) ``log_ai_usage_for_others``, and the person must see the
    issue. Unassigned usage of the person or the agent needs nothing, anybody
    else's needs an administrator person (``is_global_admin``).

    *audit* False is for a probe that drops what it may not use (an inferred
    attribution hint, an agent session's issue): the refusal is raised but
    not audited, since nobody asked for that write.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    owns = target.id in (actor.id, principal.on_behalf_of_id)
    permission = Permission.LOG_AI_USAGE if owns else Permission.LOG_AI_USAGE_FOR_OTHERS
    code = await _ai_usage_log_refusal(session, actor, principal, permission, owns, project_id, issue_id)
    if code is None:
        return
    if audit:
        await acting_principal.refuse(session, actor, principal, permission, project_id, code)
    raise acting_principal.refusal_error(code)


async def _ai_usage_log_refusal(
    session: AsyncSession,
    actor: User,
    principal: acting_principal.ActingPrincipal,
    permission: Permission,
    owns: bool,
    project_id: int | None,
    issue_id: int | None,
) -> str | None:
    """Why :func:`ai_usage_log` refuses the person: a refusal code, or None."""
    if project_id is not None:
        items: list[acting_principal.Item] = [("issue", issue_id)] if issue_id is not None else []
        return await acting_principal.person_refusal(session, actor, permission, project_id, items)
    if owns:
        return None
    from specivo.models.user import User as UserModel
    from specivo.services.api_key_scope import is_global_admin

    person = await session.get(UserModel, principal.on_behalf_of_id)
    if person is None or person.status != "active" or person.is_system_principal:
        return acting_principal.CODE_INACTIVE
    return None if is_global_admin(person) else acting_principal.CODE_NOT_PERMITTED


async def ai_usage_move(
    session: AsyncSession, actor: User, entry: AiUsageEntry, project_id: int | None, issue_id: int | None
) -> None:
    """A move of AI usage *entry* to *project_id* and *issue_id* within its project: the person sees the new issue.

    Called after :func:`ai_usage_edit` (which checked the entry where it is)
    and after the actor's own move check. A move to another project, or out
    of any, is checked like logging the entry there in its user's name: the
    actor's check (``AiUsageService.require_can_log``) runs
    :func:`ai_usage_log`, so nothing is left to do here for it.
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    if project_id is not None and project_id == entry.project_id:
        await require_person_rule(session, actor, Permission.VIEW_ISSUES, project_id, _anyone, issue_ids=[issue_id])


async def _anyone(_person: User) -> bool:
    """A :data:`PersonRule` every active person passes (only the issues of the write are checked)."""
    return True


async def _unassigned_ai_usage_edit(
    session: AsyncSession, actor: User, entry: AiUsageEntry, *, agents_own: bool, owns: bool
) -> None:
    """:func:`ai_usage_edit` for an entry without a project: anybody else's needs an administrator person."""
    from specivo.services.api_key_scope import is_global_admin

    async def rule(person: User) -> bool:
        if agents_own:
            return True
        if not owns and not is_global_admin(person):
            return False
        return await _person_reads_ai_usage(session, person.id, entry.id)

    permission = Permission.LOG_AI_USAGE if owns else Permission.MANAGE_AI_USAGE
    await require_person_rule(session, actor, permission, None, rule)


async def _person_reads_ai_usage(session: AsyncSession, person_id: int | None, entry_id: int) -> bool:
    """Whether the person *person_id* may open AI usage entry *entry_id* (``AiUsageService.get_visible``)."""
    from specivo.models.user import User as UserModel
    from specivo.services.ai_usage_service import AiUsageService

    person = await session.get(UserModel, person_id) if person_id is not None else None
    if person is None:  # pragma: no cover - the permission check refused a missing person already
        return False
    try:
        await AiUsageService().get_visible(session, entry_id, person)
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


async def wiki_page_tags(session: AsyncSession, actor: User, project_id: int, page_ids: Iterable[int]) -> None:
    """A change of the tags of wiki pages *page_ids* of *project_id*: the person needs ``manage_wiki`` and sees each.

    The REST routes and ``specivo_tag`` check the permission before the page
    lookup (``TagService.require_write``, no page yet: a refusal does not
    tell which slugs exist) and again with the page once it is found.
    """
    await require_in_project(session, actor, Permission.MANAGE_WIKI, project_id, wiki_page_ids=page_ids)


async def project_setup_write(session: AsyncSession, actor: User, permission: Permission, project_id: int) -> None:
    """A change of *project_id*'s setup that needs *permission*, for the person as for the actor.

    ``manage_versions``: a version created, edited or deleted;
    ``manage_sprints``: a sprint created, edited, deleted, started or
    completed (completing moves the open issues out of the sprint: that is
    part of the sprint's lifecycle, so ``manage_sprints`` covers it, as it
    does for the actor, without ``edit_issues`` on each issue);
    ``manage_project``: the tag vocabulary, metadata schemas and presets,
    the project's settings, modules and members, a new parent project,
    outgoing webhooks, repository integrations, billing rates, the search
    language and reindex, a concept extraction run and a link graph rebuild;
    ``manage_members``: a role picked for ``$git``. The callers check the
    actor first (REST helpers, MCP tools), then this.
    """
    await require_in_project(session, actor, permission, project_id)


async def managed_project(session: AsyncSession, key: str, actor: User, permission: Permission) -> Project:
    """Project *key* for a change of its setup by *actor*: 404 unless reachable, 403 without *permission*.

    ``ProjectService.get_permitted_by_key`` for the actor, then
    :func:`project_setup_write` for the person an agent works for. An
    administrator agent whose admin rights its person holds back is refused
    as at the admin API (audited, ``acting_principal.refuse_held_back_admin``)
    when its own roles do not grant *permission*; a 404 stays a 404, audited.
    """
    from specivo.services.project_service import ProjectService

    try:
        project = await ProjectService().get_permitted_by_key(session, key.upper(), actor, permission)
    except PermissionDeniedError:
        await acting_principal.refuse_held_back_admin(session, actor)
        raise
    except NotFoundError:
        await acting_principal.audit_held_back_admin(session, actor)
        raise
    await project_setup_write(session, actor, permission, project.id)
    return project


def _acts_for_someone_else(actor: User) -> bool:
    """Whether *actor* is the current principal's actor working for somebody else (else nothing to check)."""
    principal = acting_principal.principal_for(actor.id)
    return principal is not None and principal.acts_for_someone_else
