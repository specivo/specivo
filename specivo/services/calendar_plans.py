"""Calendar items of plans: ``version`` (its date) and ``sprint`` (its range).

Which projects: ``project:KEY`` reads that project; ``me`` and
``user:<login>`` read the projects where the person has open assigned issues
the reader may see. Of those, only projects where the reader holds
``view_issues`` with the issue tracking module on are read.

A version is listed on its ``effective_date`` and carries
``version_overdue`` when it is open, dated before today and still has open
issues the reader may see. A sprint is an all-day span from its start to its
end date (one of them alone is a one-day item). Both carry their ref
(``version:ACME/1.4.0``, ``sprint:ACME/Sprint 12``: :mod:`specivo.services.plan_refs`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import ClassVar

from sqlalchemy import func, select

from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.models.version import Version
from specivo.services.calendar_access import query_readable, readable_project_ids
from specivo.services.calendar_markers import (
    CLOSED_CATEGORIES,
    SPRINT_COMPLETED,
    VERSION_CLOSED,
    version_rules,
    versions_with_open_issues,
)
from specivo.services.calendar_model import MAX_ITEMS, SPRINT, VERSION, CalendarItem, CalendarQuery
from specivo.services.plan_refs import sprint_ref, version_ref


def version_url(project_key: str, version_id: int) -> str:
    """The page of a version."""
    return f"/projects/{project_key}/versions/{version_id}/"


def sprint_url(project_key: str, sprint_id: int) -> str:
    """The page of a sprint."""
    return f"/projects/{project_key}/sprints/{sprint_id}/"


async def plan_projects(query: CalendarQuery) -> dict[int, str]:
    """The readable projects of *query*'s scope whose versions and sprints are listed, as ``{id: key}``."""
    if query.scope.project is not None:
        candidates = {query.scope.project.id}
    else:
        stmt = (
            select(Issue.project_id)
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(
                Issue.assigned_to_id == query.scope.subject_id,
                IssueStatus.category.not_in(CLOSED_CATEGORIES),
                await query_readable(query),
            )
            .distinct()
        )
        candidates = set((await query.session.execute(stmt)).scalars())
    readable = await readable_project_ids(query.session, query.reader, candidates)
    if not readable:
        return {}
    rows = await query.session.execute(select(Project.id, Project.key).where(id_in(Project.id, sorted(readable))))
    return dict(rows.tuples().all())


class PlanItems:
    """The provider of ``version`` and ``sprint`` items (see the module docstring)."""

    kinds: ClassVar[frozenset[str]] = frozenset({VERSION, SPRINT})

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        """The versions and sprints of *query*, each kind read with at most ``MAX_ITEMS + 1`` rows."""
        if not query.kinds & self.kinds or query.window.empty:
            return []
        projects = await plan_projects(query)
        if not projects:
            return []
        out: list[CalendarItem] = []
        if VERSION in query.kinds:
            out += await _versions(query, projects)
        if SPRINT in query.kinds:
            out += await _sprints(query, projects)
        return out


async def _versions(query: CalendarQuery, projects: dict[int, str]) -> list[CalendarItem]:
    window = query.window
    stmt = (
        select(Version)
        .where(
            id_in(Version.project_id, sorted(projects)),
            Version.effective_date.between(window.first_day, window.last_day),
        )
        .order_by(Version.effective_date, Version.id)
        .limit(MAX_ITEMS + 1)
    )
    versions = list((await query.session.execute(stmt)).scalars())
    late = [v.id for v in versions if v.effective_date is not None and v.effective_date < window.today]
    readable = query.scope.readable_for(query.reader)
    with_open = await versions_with_open_issues(query.session, query.reader, late, readable=readable)
    clashes = await _ref_clashes(query, Version, versions)
    return [
        CalendarItem(
            kind=VERSION,
            title=version.name,
            url=version_url(projects[version.project_id], version.id),
            ref=version_ref(projects[version.project_id], version.name, version.id, **clashes(version)),
            project_key=projects[version.project_id],
            start=version.effective_date,  # type: ignore[arg-type]  # filtered: not None
            status=version.status,
            closed=version.status == VERSION_CLOSED,
            markers=version_rules(
                version.status, version.effective_date, window.today, has_open_issues=version.id in with_open
            ),
            source_id=version.id,
            updated_at=version.updated_at,
        )
        for version in versions
    ]


async def _sprints(query: CalendarQuery, projects: dict[int, str]) -> list[CalendarItem]:
    window = query.window
    first = func.coalesce(Sprint.start_date, Sprint.end_date)
    last = func.coalesce(Sprint.end_date, Sprint.start_date)
    stmt = (
        select(Sprint)
        .where(id_in(Sprint.project_id, sorted(projects)), first <= window.last_day, last >= window.first_day)
        .order_by(first, Sprint.id)
        .limit(MAX_ITEMS + 1)
    )
    out: list[CalendarItem] = []
    sprints = list((await query.session.execute(stmt)).scalars())
    clashes = await _ref_clashes(query, Sprint, sprints)
    for sprint in sprints:
        start = sprint.start_date or sprint.end_date
        end = sprint.end_date if sprint.start_date is not None and sprint.end_date != sprint.start_date else None
        out.append(
            CalendarItem(
                kind=SPRINT,
                title=sprint.name,
                url=sprint_url(projects[sprint.project_id], sprint.id),
                ref=sprint_ref(projects[sprint.project_id], sprint.name, sprint.id, **clashes(sprint)),
                project_key=projects[sprint.project_id],
                start=start,  # type: ignore[arg-type]  # filtered: one date is set
                end=end,
                status=sprint.status,
                closed=sprint.status == SPRINT_COMPLETED,
                source_id=sprint.id,
                updated_at=sprint.updated_at,
            )
        )
    return out


async def _ref_clashes(
    query: CalendarQuery, model: type[Version] | type[Sprint], rows: Sequence[Version | Sprint]
) -> Callable[[Version | Sprint], dict[str, bool]]:
    """What keeps each row's ref from naming it (``plan_refs._named_ref``); one statement for all *rows*.

    ``not_oldest``: an older row of its project has its name (the name names
    that one). ``id_is_a_name``: a row of its project is named with its id's
    digits (that name wins over the id).
    """
    if not rows:
        return lambda _row: {"not_oldest": False, "id_is_a_name": False}
    texts = sorted({row.name for row in rows} | {str(row.id) for row in rows})
    stmt = (
        select(model.project_id, model.name, func.min(model.id))
        .where(id_in(model.project_id, sorted({row.project_id for row in rows})), model.name.in_(texts))
        .group_by(model.project_id, model.name)
    )
    oldest = {(project_id, name): first for project_id, name, first in await query.session.execute(stmt)}

    def of(row: Version | Sprint) -> dict[str, bool]:
        return {
            "not_oldest": oldest.get((row.project_id, row.name), row.id) != row.id,
            "id_is_a_name": (row.project_id, str(row.id)) in oldest,
        }

    return of
