"""Overdue and at-risk markers of calendar items: the rules, and their batch loader.

The rules (wiki "Calendar and Scheduling", section 2) are pure functions over
plain values, so a table of cases tests them without a database:

==================================  =====================================================================
Marker                              Rule
==================================  =====================================================================
``overdue``                         open issue whose due date is before today (in the reader's zone)
``due_after_version``               open issue due after its target version's date
``due_after_sprint``                open issue due after its sprint's end date
``starts_before_predecessor_ends``  open issue that starts before a ``precedes`` predecessor's due date
                                    plus the relation's delay (``scheduling_planner.violations``)
``version_overdue``                 open version whose date is before today while it has open issues
==================================  =====================================================================

An item is ``at_risk`` when any marker but ``overdue`` is set. Closed issues
get no markers.

:func:`issue_markers` loads what the rules need for many issues in a fixed
number of queries (no query per issue). A marker that would need an item the
reader may not see is not set at all: a predecessor the reader cannot see
neither marks its successor nor appears in its text, and a version or sprint
of a project the reader cannot reach is not compared with. The open issues
that make a version overdue are only those the reader may see.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, StatusCategory
from specivo.models.relation import IssueRelation
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.calendar_access import readable_issues_clause, readable_project_ids
from specivo.services.calendar_model import (
    DUE_AFTER_SPRINT,
    DUE_AFTER_VERSION,
    OVERDUE,
    STARTS_BEFORE_PREDECESSOR_ENDS,
    VERSION_OVERDUE,
    Marker,
)
from specivo.services.entity_link_types import issue_ref
from specivo.services.scheduling_planner import Link, Node, violations

#: Status categories of a closed issue.
CLOSED_CATEGORIES = (StatusCategory.done, StatusCategory.closed)
#: The relation type whose constraint ``starts_before_predecessor_ends`` checks.
PRECEDES = "precedes"
#: A version in this status is not open.
VERSION_CLOSED = "closed"
#: A sprint in this status is over.
SPRINT_COMPLETED = "completed"


@dataclass(frozen=True, slots=True)
class IssueFacts:
    """What the rules read of an issue."""

    id: int
    start: date | None
    due: date | None
    closed: bool
    fixed_version_id: int | None = None
    sprint_id: int | None = None


@dataclass(frozen=True, slots=True)
class Deadline:
    """A version's date or a sprint's end, with its name (what the marker text shows)."""

    name: str
    on: date | None


@dataclass(frozen=True, slots=True)
class Predecessor:
    """A broken ``precedes`` constraint: the visible predecessor's ref and due date."""

    ref: str
    due: date


def _past(due: date, before: date | None) -> bool:
    return before is not None and due > before


def _deadline_marker(code: str, due: date, deadline: Deadline | None) -> list[Marker]:
    """*code* when *due* is after *deadline*'s date (a version's date, a sprint's end)."""
    if deadline is None or not _past(due, deadline.on):
        return []
    return [Marker(code, name=deadline.name, on=deadline.on)]


def issue_rules(
    issue: IssueFacts,
    today: date,
    *,
    version: Deadline | None = None,
    sprint: Deadline | None = None,
    predecessors: Sequence[Predecessor] = (),
) -> tuple[Marker, ...]:
    """The markers of *issue* (none for a closed one); *today* is the reader's."""
    if issue.closed:
        return ()
    found: list[Marker] = []
    if issue.due is not None:
        found += [Marker(OVERDUE, on=issue.due)] if issue.due < today else []
        found += _deadline_marker(DUE_AFTER_VERSION, issue.due, version)
        found += _deadline_marker(DUE_AFTER_SPRINT, issue.due, sprint)
    found += [Marker(STARTS_BEFORE_PREDECESSOR_ENDS, ref=p.ref, on=p.due) for p in predecessors]
    return tuple(found)


def version_rules(status: str, on: date | None, today: date, *, has_open_issues: bool) -> tuple[Marker, ...]:
    """``version_overdue`` for an open version dated before *today* that still has open issues.

    A ``locked`` version counts as open: it takes no new issues but its open ones are still late.
    """
    if status != VERSION_CLOSED and on is not None and on < today and has_open_issues:
        return (Marker(VERSION_OVERDUE, on=on),)
    return ()


async def issue_markers(
    session: AsyncSession,
    reader: User,
    issues: Sequence[IssueFacts],
    today: date,
    *,
    readable: ColumnElement[bool] | None = None,
) -> dict[int, tuple[Marker, ...]]:
    """The markers of each of *issues* (by id), as *reader* may see them; four queries whatever their number.

    *readable* is the reader's ``readable_issues_clause`` when the caller has built it already.
    """
    open_issues = [issue for issue in issues if not issue.closed]
    if not open_issues:
        return {}
    versions = await _deadlines(session, reader, Version, {i.fixed_version_id for i in open_issues})
    sprints = await _deadlines(session, reader, Sprint, {i.sprint_id for i in open_issues})
    predecessors = await _broken_predecessors(session, reader, open_issues, readable)
    out: dict[int, tuple[Marker, ...]] = {}
    for issue in open_issues:
        markers = issue_rules(
            issue,
            today,
            version=versions.get(issue.fixed_version_id) if issue.fixed_version_id else None,
            sprint=sprints.get(issue.sprint_id) if issue.sprint_id else None,
            predecessors=predecessors.get(issue.id, ()),
        )
        if markers:
            out[issue.id] = markers
    return out


async def _deadlines(
    session: AsyncSession, reader: User, model: type[Version] | type[Sprint], ids: Iterable[int | None]
) -> dict[int, Deadline]:
    """Names and dates of the versions (``effective_date``) or sprints (``end_date``) of *ids*.

    Only those of projects where *reader* holds ``view_issues`` (module on), the
    rule that lists versions and sprints, so a marker never names one the
    agenda itself would hide.
    """
    wanted = sorted({i for i in ids if i is not None})
    if not wanted:
        return {}
    column = Version.effective_date if model is Version else Sprint.end_date
    stmt = select(model.id, model.name, column, model.project_id).where(model.id.in_(wanted), column.is_not(None))
    rows = (await session.execute(stmt)).tuples().all()
    readable = await readable_project_ids(session, reader, {project_id for *_rest, project_id in rows})
    return {row_id: Deadline(name, on) for row_id, name, on, project_id in rows if project_id in readable}


async def _broken_predecessors(
    session: AsyncSession, reader: User, issues: Sequence[IssueFacts], readable: ColumnElement[bool] | None
) -> dict[int, list[Predecessor]]:
    """For each of *issues*, the visible predecessors whose ``precedes`` constraint its dates break."""
    links = await _precedes_links(session, [issue.id for issue in issues if issue.start or issue.due])
    if not links:
        return {}
    # Only predecessors the reader may see: a hidden one is not a node, so it breaks nothing here.
    shown = await _visible_predecessors(session, reader, {link.predecessor_id for link in links}, readable)
    nodes = [node for node, _pred in shown.values()]
    nodes += [Node(i.id, i.start, i.due, closed=i.closed) for i in issues if i.id not in shown]
    out: dict[int, list[Predecessor]] = defaultdict(list)
    for broken in violations(nodes, links):
        out[broken.successor_id].append(shown[broken.predecessor_id][1])
    return out


async def _precedes_links(session: AsyncSession, successor_ids: Sequence[int]) -> list[Link]:
    if not successor_ids:
        return []
    rows = await session.execute(
        select(IssueRelation.issue_from_id, IssueRelation.issue_to_id, IssueRelation.delay).where(
            IssueRelation.relation_type == PRECEDES, IssueRelation.issue_to_id.in_(successor_ids)
        )
    )
    return [Link(pred, succ, delay) for pred, succ, delay in rows.all()]


async def _visible_predecessors(
    session: AsyncSession, reader: User, ids: set[int], readable: ColumnElement[bool] | None
) -> dict[int, tuple[Node, Predecessor]]:
    """The predecessors among *ids* that have a due date and that *reader* may see, as planner nodes with refs."""
    rows = await session.execute(
        select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.start_date, Issue.due_date).where(
            Issue.id.in_(sorted(ids)),
            Issue.due_date.is_not(None),
            readable if readable is not None else await readable_issues_clause(session, reader),
        )
    )
    return {
        row.id: (
            Node(row.id, row.start_date, row.due_date),
            Predecessor(issue_ref(row.project_key, row.sequence_number), row.due_date),
        )
        for row in rows.all()
    }


async def versions_with_open_issues(
    session: AsyncSession, reader: User, version_ids: Iterable[int], *, readable: ColumnElement[bool] | None = None
) -> set[int]:
    """The ids among *version_ids* that target at least one open issue *reader* may see.

    *readable* is the reader's ``readable_issues_clause`` when the caller has built it already.
    """
    wanted = sorted(set(version_ids))
    if not wanted:
        return set()
    stmt = (
        select(Issue.fixed_version_id)
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(
            and_(Issue.fixed_version_id.in_(wanted), IssueStatus.category.not_in(CLOSED_CATEGORIES)),
            readable if readable is not None else await readable_issues_clause(session, reader),
        )
        .distinct()
    )
    return {row for row in (await session.execute(stmt)).scalars() if row is not None}
