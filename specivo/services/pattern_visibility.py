"""Who may see a recurring pattern: the one read rule every pattern read goes through.

A pattern is seen like the issues it generates. A reader sees a pattern of a
project when:

1. the project is within the authenticating API key's project limit;
2. the reader holds ``view_issues`` there, and the pattern passes the reader's
   issue visibility (``IssueService._get_best_visibility``): at ``all`` or
   ``default`` a pattern that is not private, or a private one that is theirs;
   at ``own`` only a pattern that is theirs; a role that also shows other
   people's private issues (``issue_visibility_level.ALL_WITH_PRIVATE``)
   shows every pattern of the project. Theirs is
   ``issue_ownership.own_clause_on`` over the pattern's author, template
   assignee and the person the author worked for (``author_person_id``), the
   same rule the issue visibility applies. Administrators see every pattern
   (``api_key_scope.acts_as_admin``);
3. **an agent acting for a person** (``acting_principal``): the person sees
   the pattern too, by rules 1 and 2, and is active. The stricter of both
   decides, so an agent never reads a pattern its person could not (the
   issue and meeting read rules intersect the same way).

For anyone else the pattern does not exist: a read, an update, a delete and
an occurrence operation answer the same 404 as an unknown id
(:func:`pattern_not_found`), and lists and counts leave it out. The rule is one
SQL predicate (:func:`visible_in_projects_clause`): the pattern list and pages,
the REST and MCP tools, and the calendar's agenda and ICS feeds
(``calendar_recurring.visible_patterns``) all filter by it, so they cannot
drift apart.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import and_, false, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import NotFoundError
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services import acting_principal, issue_ownership, issue_visibility_level
from specivo.services.api_key_scope import acts_as_admin, project_in_scope
from specivo.services.issue_service import IssueService

_issues = IssueService()


def pattern_not_found(pattern_id: int) -> NotFoundError:
    """The one answer for a pattern that does not exist, is in another project, or is hidden from the reader."""
    return NotFoundError(f"Recurring pattern {pattern_id} not found")


def own_patterns_clause(user: User) -> ColumnElement[bool]:
    """The patterns that are *user*'s own (``issue_ownership.own_clause_on`` over the template)."""
    return issue_ownership.own_clause_on(
        user,
        author_id=RecurringPattern.author_id,
        assigned_to_id=RecurringPattern.template_assigned_to_id,
        on_behalf_of_id=RecurringPattern.author_person_id,
    )


def patterns_at_visibility(user: User, visibility: str | None) -> ColumnElement[bool]:
    """The patterns *user* sees at issue *visibility* (``IssueService._visibility_clause`` over patterns)."""
    if visibility == issue_visibility_level.ALL_WITH_PRIVATE:
        return true()
    if visibility in ("all", "default"):
        return or_(RecurringPattern.is_private.is_(False), own_patterns_clause(user))
    if visibility == "own":
        return own_patterns_clause(user)
    return false()


async def visible_patterns_clause(session: AsyncSession, reader: User, project: Project) -> ColumnElement[bool]:
    """A predicate over ``recurring_patterns`` selecting the patterns of *project* that *reader* may see."""
    return await visible_in_projects_clause(session, reader, [project])


async def visible_in_projects_clause(
    session: AsyncSession, reader: User, projects: Iterable[Project]
) -> ColumnElement[bool]:
    """A predicate over ``recurring_patterns`` selecting the patterns of *projects* that *reader* may see.

    The module docstring's rule, restricted to *projects*. For an agent acting
    for a person it is the stricter of both, the person read once whatever the
    number of projects; a missing or inactive person sees nothing. The
    projects are grouped by visibility level, so the predicate has one branch
    per level, not per project.
    """
    wanted = list(projects)
    clause = await _reader_clause(session, reader, wanted)
    principal = acting_principal.principal_for(reader.id)
    if principal is None or not principal.acts_for_someone_else:
        return clause
    # Read afresh, like the meeting read rule: a deactivation takes effect at once.
    person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
    if person is None or person.status != "active" or person.is_system_principal:
        return false()
    return and_(clause, await _reader_clause(session, person, wanted))


async def _reader_clause(session: AsyncSession, user: User, projects: list[Project]) -> ColumnElement[bool]:
    """Rules 1 and 2 for *user* alone over *projects*."""
    in_scope = [project for project in projects if project_in_scope(project.id)]
    if acts_as_admin(user):
        return RecurringPattern.project_id.in_([project.id for project in in_scope])
    by_level: dict[str, list[int]] = defaultdict(list)
    for project in in_scope:
        level = await _issues._get_best_visibility(session, user, project)
        if level is not None:
            by_level[level].append(project.id)
    branches = [
        and_(RecurringPattern.project_id.in_(ids), patterns_at_visibility(user, level))
        for level, ids in sorted(by_level.items())
    ]
    return or_(*branches) if branches else false()


async def list_visible(session: AsyncSession, reader: User, project: Project) -> list[RecurringPattern]:
    """The patterns of *project* that *reader* may see, newest first."""
    stmt = (
        select(RecurringPattern)
        .where(RecurringPattern.project_id == project.id, await visible_patterns_clause(session, reader, project))
        .order_by(RecurringPattern.id.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_visible(session: AsyncSession, reader: User, project: Project, pattern_id: int) -> RecurringPattern:
    """Pattern *pattern_id* of *project* if *reader* may see it; else :func:`pattern_not_found` (404)."""
    stmt = select(RecurringPattern).where(
        RecurringPattern.id == pattern_id,
        RecurringPattern.project_id == project.id,
        await visible_patterns_clause(session, reader, project),
    )
    pattern = (await session.execute(stmt)).scalar_one_or_none()
    if pattern is None:
        raise pattern_not_found(pattern_id)
    return pattern
