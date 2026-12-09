"""Which issues a recurring pattern generated a reader may see: one rule for every occurrence lookup.

A generated issue is seen by the issue visibility rule of the pattern's
project (``IssueService.project_visible_issues_clause``). For an agent acting
for a person (``acting_principal``) the person must see it too, as for the
pattern itself (``pattern_visibility``): the stricter of both decides.

Every lookup resolves the reader's visibility first, whether an issue exists
or not, and filters in the same statement, so an occurrence without an issue
and one whose issue is hidden cost the same queries: neither a result nor a
timing tells them apart. A skip or override does not act on an issue moved to
another project since it was generated (it is not the pattern's to change any
more: counted as none); the reads judge a moved issue where it is now.

Uses:

- a skip or override acts on the occurrence's issue only when the caller may
  see it (:func:`occurrence_issue`). When an agent may see it but its person
  may not, the call is treated as for a caller who cannot see it (recorded,
  issue left alone, its id not returned) and the refusal is audited
  (``on_behalf_of_refused``, throttled), as the "on behalf of" guards do;
- ``last_generated_occurrence_at`` is shown only to a reader who may see the
  issue generated for it (:func:`seen_latest_generated`);
- an occurrence preview that leaves generated occurrences out leaves out
  only those whose issue the reader may see (:func:`seen_generated_occurrences`),
  and so do the calendar and the calendar feeds (``calendar_recurring``,
  over :func:`everywhere_clause`): an occurrence whose issue is hidden shows
  as not generated yet, with no gap and no ``EXDATE`` in its place.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, false, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission

_issues = IssueService()


@dataclass(frozen=True)
class ReaderClauses:
    """The issues a reader sees in one project: by its own roles, and by its person's when it is an agent.

    ``person`` is None when the reader does not act for somebody else.
    """

    actor: ColumnElement[bool]
    person: ColumnElement[bool] | None

    @property
    def both(self) -> ColumnElement[bool]:
        """The issues the reader and its person (if any) both see."""
        return self.actor if self.person is None else and_(self.actor, self.person)


async def reader_clauses(session: AsyncSession, reader: User, project: Project) -> ReaderClauses:
    """The predicates over ``issues`` selecting what *reader* (and its person) sees in *project*.

    The person is read afresh, like the pattern read rule: a deactivation
    counts at once, and a missing or inactive person sees nothing.
    """
    actor = await _visible_in(session, reader, project)
    principal = acting_principal.principal_for(reader.id)
    if principal is None or not principal.acts_for_someone_else:
        return ReaderClauses(actor, None)
    person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
    if person is None or person.status != "active" or person.is_system_principal:
        return ReaderClauses(actor, false())
    return ReaderClauses(actor, await _visible_in(session, person, project))


async def everywhere_clause(session: AsyncSession, reader: User) -> ColumnElement[bool]:
    """A cross-project predicate over ``issues``: what *reader* (and its person, when it is an agent) sees.

    ``IssueService.visible_issues_clause`` for each, cached per session, so a
    lookup over many projects costs the same as over one.
    """
    actor = await _issues.visible_issues_clause(session, reader)
    clause = true() if actor is None else actor
    principal = acting_principal.principal_for(reader.id)
    if principal is None or not principal.acts_for_someone_else:
        return clause
    person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
    if person is None or person.status != "active" or person.is_system_principal:
        return false()
    seen = await _issues.visible_issues_clause(session, person)
    return clause if seen is None else and_(clause, seen)


async def _visible_in(session: AsyncSession, user: User, project: Project) -> ColumnElement[bool]:
    clause = await _issues.project_visible_issues_clause(session, user, project)
    return true() if clause is None else clause


def _generated_in(pattern_id: int, project: Project) -> ColumnElement[bool]:
    return and_(Issue.recurring_pattern_id == pattern_id, Issue.project_id == project.id)


async def occurrence_issue(
    session: AsyncSession,
    pattern: RecurringPattern,
    project: Project,
    occurrence_at: datetime,
    actor: User,
    permission: Permission,
) -> Issue | None:
    """The issue generated for *occurrence_at* that *actor* may act on; None when there is none or it is hidden.

    One statement whatever the answer (module docstring). When *actor* is an
    agent that sees the issue but its person does not, the refusal is audited
    with *permission* (the write the issue would have taken) and None is
    returned, as for an issue *actor* cannot see.
    """
    clauses = await reader_clauses(session, actor, project)
    person_sees = true() if clauses.person is None else clauses.person
    stmt = select(Issue, person_sees.label("person_sees")).where(
        _generated_in(pattern.id, project), Issue.original_occurrence_at == occurrence_at, clauses.actor
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return None
    issue, seen_by_person = row
    if seen_by_person:
        return issue
    principal = acting_principal.principal_for(actor.id)
    if principal is not None:
        await acting_principal.audit_refusal(
            session, actor, principal, permission, project.id, acting_principal.CODE_NOT_PERMITTED
        )
    return None


async def seen_latest_generated(session: AsyncSession, reader: User, patterns: Iterable[RecurringPattern]) -> set[int]:
    """Ids of *patterns* whose latest generated issue *reader* may see.

    That is the issue generated for ``last_generated_occurrence_at``, wherever
    it is now (an issue moved to another project counts where it is); one
    query for any number of patterns, run even when none has generated
    anything.
    """
    pairs = [
        (pattern.id, pattern.last_generated_occurrence_at)
        for pattern in patterns
        if pattern.last_generated_occurrence_at is not None
    ]
    seen = await everywhere_clause(session, reader)
    matches = tuple_(Issue.recurring_pattern_id, Issue.original_occurrence_at).in_(pairs) if pairs else false()
    stmt = select(Issue.recurring_pattern_id).where(matches, seen)
    return {pattern_id for pattern_id in (await session.execute(stmt)).scalars() if pattern_id is not None}


async def seen_generated_occurrences(session: AsyncSession, reader: User, pattern: RecurringPattern) -> set[datetime]:
    """The occurrences of *pattern* whose generated issue *reader* may see, wherever the issue is now."""
    stmt = select(Issue.original_occurrence_at).where(
        Issue.recurring_pattern_id == pattern.id,
        Issue.original_occurrence_at.is_not(None),
        await everywhere_clause(session, reader),
    )
    return {occ for occ in (await session.execute(stmt)).scalars() if occ is not None}
