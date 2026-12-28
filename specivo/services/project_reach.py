"""Who reaches a project at all: the rule behind ``ProjectService.require_project_access``.

Reaching a project grants nothing by itself (what can be read there is
decided by ``check_permission`` and issue visibility), but it does reveal the
project: its existence, name and description, and whatever gates on reach
alone (members, versions, sprints, tags, metadata schemas, saved filters).

For one reader (:func:`require_own_reach`, :func:`own_reach_clause`):

- administrators reach every project;
- the anonymous user reaches a project only while its anonymous role applies
  there (``permission_service.anonymous_role``);
- signed-in users reach every public project, and a private one through a
  membership held by the user or by a user group they belong to.

**An agent's person.** An agent working for a person reaches only the
projects both it and that person reach (``acting_principal.read_binding``,
``issue_read_rule.for_both``), the same rule as for its reads: it never shows
its person a project the person could not open. A missing or inactive person
reaches nothing. A project the agent reaches but its person does not answers
like a missing one (404), and the refusal is audited
(``on_behalf_of_refused``, reason ``on_behalf_of_not_permitted``, or
``on_behalf_of_inactive`` for a person who is not active), naming the project
and no permission: what administrators can investigate stays the same as for
the guard's 403 on writes.

The refusal of a person's reach raises :class:`PersonReachRefusedError` (a
``NotFoundError``), so a caller that audits its own 404 can tell that this one
is audited already. A read nobody asked for in a request, such as a calendar
client polling an agent's feed, runs under :func:`quietly`: it is refused the
same way but writes no audit row (the client, not the agent, made the call).

Everyone is narrowed to the authenticating API key's project limit
(``specivo.services.api_key_scope``), applied by the callers in
``ProjectService``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from sqlalchemy import and_, false, or_, select, text

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError
from specivo.models.project import PROJECT_STATUS_ACTIVE, Project
from specivo.services import acting_principal
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.issue_read_rule import for_both
from specivo.services.permission_service import anonymous_role, member_principal_clause, membership_roles

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.user import User


#: Whether reach refusals of an agent's person go unaudited in this context (:func:`quietly`).
_quiet: ContextVar[bool] = ContextVar("specivo_project_reach_quiet", default=False)


class PersonReachRefusedError(NotFoundError):
    """The 404 for a project an agent reaches but its person does not; already audited (or :func:`quietly`)."""


def not_found(project: Project) -> NotFoundError:
    """The one answer for a project the caller may not reach."""
    return NotFoundError(f"Project '{project.key}' not found")


@contextmanager
def quietly() -> Iterator[None]:
    """Refuse a person's reach without an audit row, for a read that is not the agent's request."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


async def require_reach(session: AsyncSession, project: Project, user: User) -> None:
    """Raise unless *user* reaches *project*, and for an agent its person too (module docstring).

    ``AnonymousAccessDeniedError`` for the anonymous user, else ``NotFoundError``.
    The API key's project limit is the caller's.
    """
    await require_own_reach(session, project, user)
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return
    if binding.person is not None and await reaches(session, project, binding.person):
        return
    principal = acting_principal.principal_for(user.id)
    if principal is not None and not _quiet.get():
        code = acting_principal.CODE_NOT_PERMITTED if binding.person else acting_principal.CODE_INACTIVE
        await acting_principal.audit_refusal(session, user, principal, None, project.id, code)
    raise PersonReachRefusedError(f"Project '{project.key}' not found")


async def reaches_quietly(session: AsyncSession, project: Project, user: User) -> bool:
    """Whether :func:`require_reach` would admit *user*, with no audit row: for a check that is not a request.

    For a page that only decides what to show (a project's lineage), where a
    refusal is not something the agent asked for.
    """
    if project.deleting_at is not None:
        return False
    if user.is_anonymous:
        return await anonymous_role(session, project) is not None
    if not await reaches(session, project, user):
        return False
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return True
    return binding.person is not None and await reaches(session, project, binding.person)


async def require_own_reach(session: AsyncSession, project: Project, user: User) -> None:
    """Raise unless *user* reaches *project* by their own rule (no agent binding, no key limit)."""
    if project.deleting_at is not None:
        raise not_found(project)
    if user.is_anonymous:
        if await anonymous_role(session, project) is None:
            raise AnonymousAccessDeniedError()
        return
    if not await reaches(session, project, user):
        raise not_found(project)


async def reaches(session: AsyncSession, project: Project, user: User) -> bool:
    """Whether the signed-in *user* reaches *project* by their own rule."""
    if project.deleting_at is not None:
        return False
    if acts_as_admin(user) or project.is_public:
        return True
    # The membership rows the permission checks resolve (and cache for the
    # session): a page that has checked a permission here asks nothing again.
    return await membership_roles(session, user, project) is not None


async def reach_clause(session: AsyncSession, user: User) -> ColumnElement[bool] | None:
    """A predicate over ``projects`` matching what :func:`require_reach` admits; None for no limit."""

    async def rule(reader: User) -> ColumnElement[bool] | None:
        return await own_reach_clause(session, reader)

    admitted = await for_both(session, user, rule)
    active = Project.deleting_at.is_(None)
    return active if admitted is None else and_(active, admitted)


async def own_reach_clause(session: AsyncSession, user: User) -> ColumnElement[bool] | None:
    """:func:`reach_clause` by *user*'s own rule, before an agent's person is applied."""
    if acts_as_admin(user):
        return None
    if user.is_anonymous:
        from specivo.services.anonymous_access_service import is_anonymous_access_enabled

        if not await is_anonymous_access_enabled(session):
            return false()
        # A non-empty list is always within the ceiling
        # (ck_projects_anonymous_permissions_allowed); the predicate
        # matches ix_projects_anonymous_readable.
        return and_(
            Project.is_public.is_(True),
            Project.status == PROJECT_STATUS_ACTIVE,
            Project.anonymous_permissions.op("<>")(text("'[]'::jsonb")),
        )
    from specivo.models.member import Member

    member_projects = select(Member.project_id).where(member_principal_clause(user.id)).scalar_subquery()
    return or_(Project.is_public.is_(True), Project.id.in_(member_projects))
