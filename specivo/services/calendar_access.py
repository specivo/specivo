"""Who may see what on a calendar: scopes, readable projects, issues and recurring patterns.

Every rule here is the reader's, computed in SQL where it filters rows, so a
hidden item is never counted, capped or marked:

- **Issues** follow ``IssueService.visible_issues_clause`` (roles, private
  issues, the API key's project limit) and the project's ``issue_tracking``
  module (:func:`readable_issues_clause`).
- **Versions, sprints and recurring patterns** belong to projects where the
  reader holds ``view_issues`` with the module on
  (:func:`readable_project_ids`).
- **A recurring pattern** is seen like the issues it generates
  (``pattern_visibility.visible_patterns_clause``, shared with the pattern
  list and pages): a private pattern only by readers who would see its
  private issues.
- **Scopes** resolve to one answer for an unknown and a hidden project or
  person (:func:`resolve_scope`): the same 404, naming what the caller wrote.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, ValidationError
from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.calendar_model import (
    MAX_SCOPE_CHARS,
    SCOPE_ME,
    SCOPE_PROJECT,
    SCOPE_USER,
    CalendarQuery,
    CalendarScope,
    ResolvedScope,
)
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, check_permission, projects_granting
from specivo.services.project_service import ProjectService
from specivo.services.user_listing import visible_users_clause

#: The project module the calendar's built-in kinds belong to.
ISSUE_MODULE = "issue_tracking"

_SCOPE_HINT = "scope is me, project:KEY or user:<login>"


def parse_scope(text: str | CalendarScope | None) -> CalendarScope:
    """``me`` (also for an empty value), ``project:KEY`` or ``user:<login>``; 422 (``scope``) for anything else."""
    if isinstance(text, CalendarScope):
        return text
    value = (text or "").strip()
    if not value or value.lower() == SCOPE_ME:
        return CalendarScope(SCOPE_ME)
    kind, sep, rest = value.partition(":")
    kind, rest = kind.strip().lower(), rest.strip()
    if len(value) > MAX_SCOPE_CHARS or not sep or not rest or kind not in (SCOPE_PROJECT, SCOPE_USER):
        raise ValidationError(_SCOPE_HINT, field="scope")
    return CalendarScope(kind, rest)


def project_not_found(key: str) -> NotFoundError:
    """The one answer for a project that does not exist and one the reader may not read."""
    return NotFoundError(f"Project '{key}' not found")


def user_not_found(login: str) -> NotFoundError:
    """The one answer for a person who does not exist and one the reader may not list."""
    return NotFoundError(f"User '{login}' not found")


async def resolve_scope(session: AsyncSession, reader: User, scope: CalendarScope) -> ResolvedScope:
    """The person or project of *scope*, if *reader* may read it; else the uniform 404.

    ``project:KEY`` needs the project to be reachable and ``view_issues``
    there (with its module off the project answers, and holds nothing).
    ``user:<login>`` needs the person among those *reader* may list
    (``visible_users_clause``). An anonymous visitor gets the uniform answer
    of ``ProjectService.get_readable_by_key`` for a project.
    """
    if scope.kind == SCOPE_ME:
        return ResolvedScope(scope, subject=reader)
    if scope.kind == SCOPE_PROJECT:
        return ResolvedScope(scope, project=await _readable_project(session, reader, scope.value or ""))
    return ResolvedScope(scope, subject=await _listed_user(session, reader, scope.value or ""))


async def _readable_project(session: AsyncSession, reader: User, key: str) -> Project:
    wanted = key.strip().upper()
    try:
        project = await ProjectService().get_readable_by_key(session, wanted, reader)
    except NotFoundError:
        raise project_not_found(key) from None
    await _require_view_issues(session, reader, project, key)
    return project


async def _require_view_issues(session: AsyncSession, reader: User, project: Project, key: str) -> None:
    if not await check_permission(reader, project.id, Permission.VIEW_ISSUES, session):
        if reader.is_anonymous:
            raise AnonymousAccessDeniedError()
        raise project_not_found(key)


async def project_scope(session: AsyncSession, reader: User, project: Project) -> ResolvedScope:
    """The ``project:KEY`` scope of *project*, which *reader* already reaches: needs ``view_issues`` there.

    For a page that has loaded the project; the answers are those of :func:`resolve_scope`.
    """
    await _require_view_issues(session, reader, project, project.key)
    return ResolvedScope(CalendarScope(SCOPE_PROJECT, project.key), project=project)


async def _listed_user(session: AsyncSession, reader: User, login: str, *, active_only: bool = True) -> User:
    # Same rule as the user autocomplete: only active accounts can be named (a scope).
    stmt = select(User).where(func.lower(User.login) == login.strip().lower(), real_users_clause())
    if active_only:
        stmt = stmt.where(User.status == "active")
    visible = await visible_users_clause(session, reader)
    if visible is not None:
        stmt = stmt.where(visible)
    found = await session.scalar(stmt.limit(1))
    if found is None:
        raise user_not_found(login)
    return found


async def listed_assignee(session: AsyncSession, reader: User, login: str) -> User:
    """The person *login* names for an assignee filter, if *reader* may list them; else the uniform 404.

    Deactivated people count (their issues can still be on a calendar); hidden
    and unknown logins get the same answer, so the filter tells nothing new.
    """
    if not login.strip() or len(login) > MAX_SCOPE_CHARS:
        raise user_not_found(login[:MAX_SCOPE_CHARS])
    return await _listed_user(session, reader, login, active_only=False)


@dataclass(frozen=True, slots=True)
class AssigneeFilter:
    """An assignee filter as a page reads it: ``text`` is canonical (``me``, the stored login, or "" for none).

    ``person`` is whom it names; ``unknown`` is the login asked for when it named nobody the reader may list
    (the filter is then dropped, the same for an unknown and a hidden person).
    """

    text: str = ""
    person: User | None = None
    unknown: str = ""


async def assignee_filter(
    session: AsyncSession, reader: User, text: str, *, project: Project | None = None
) -> AssigneeFilter:
    """Resolve a page's assignee filter: ``me`` is the reader, a login one of the people *reader* may list.

    With *project*, a deactivated person counts only while they are the assignee of an issue there that
    *reader* can see (:func:`holds_readable_issue`; open or closed, dated or not), so the chip offers what the
    assignee autocomplete would, plus the people whose issues *reader* can still filter. Anyone else reads as
    an unknown login.
    """
    wanted = text.strip()
    if not wanted:
        return AssigneeFilter()
    if wanted.lower() == SCOPE_ME:
        return AssigneeFilter(SCOPE_ME, reader)
    try:
        person = await listed_assignee(session, reader, wanted)
    except NotFoundError:
        return AssigneeFilter(unknown=wanted)
    inactive = person.status != "active"
    if project is not None and inactive and not await holds_readable_issue(session, reader, person, project.id):
        return AssigneeFilter(unknown=wanted)
    return AssigneeFilter(person.login, person)


async def holds_readable_issue(session: AsyncSession, reader: User, person: User, project_id: int) -> bool:
    """Whether *person* is the assignee of an issue in the project that *reader* may see on a calendar.

    Only issues *reader* sees count, so the answer tells nothing about private issues of others.
    """
    readable = await readable_issues_clause(session, reader)
    held = select(Issue.id).where(Issue.project_id == project_id, Issue.assigned_to_id == person.id, readable)
    return bool(await session.scalar(select(exists(held))))


async def has_issue_module(session: AsyncSession, project_id: int) -> bool:
    """Whether the project has the issue tracking module on (a calendar of a project without it is empty)."""
    return bool(await session.scalar(select(module_on_clause(project_id))))


def module_on_clause(project_id_column: ColumnElement[int] | object) -> ColumnElement[bool]:
    """The project of *project_id_column* has the issue tracking module on."""
    return exists(
        select(EnabledModule.id).where(
            EnabledModule.project_id == project_id_column, EnabledModule.name == ISSUE_MODULE
        )
    )


async def readable_issues_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """The issues *reader* may see on a calendar: visible to them, in a project with issue tracking on."""
    visible = await IssueService().visible_issues_clause(session, reader)
    module_on = module_on_clause(Issue.project_id)
    return module_on if visible is None else and_(visible, module_on)


async def query_readable(query: CalendarQuery) -> ColumnElement[bool]:
    """The issues *query*'s reader may see: the clause its scope carries for them, else a new one.

    (:func:`readable_issues_clause`; a scope built for another reader lends nothing, ``ResolvedScope.readable_for``.)
    """
    carried = query.scope.readable_for(query.reader)
    if carried is not None:
        return carried
    return await readable_issues_clause(query.session, query.reader)


async def readable_project_ids(session: AsyncSession, reader: User, project_ids: Iterable[int]) -> set[int]:
    """The ids among *project_ids* where *reader* holds ``view_issues`` with the issue tracking module on."""
    ids = sorted(set(project_ids))
    if not ids:
        return set()
    projects = list((await session.execute(select(Project).where(id_in(Project.id, ids)))).scalars())
    return await projects_granting(session, reader, projects, Permission.VIEW_ISSUES, module=ISSUE_MODULE)
