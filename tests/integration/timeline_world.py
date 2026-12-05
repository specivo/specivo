"""Shared setup for the project timeline tests: people, a project with versions, a sprint and helpers.

Not a test module: the service and REST timeline tests import it. "Now" is
fixed at :data:`NOW` (2026-12-02T18:00Z: 3 December in Bangkok).

People (all non-admin but the admin):

- ``alex``: member of the home project (views, edits and adds issues,
  default visibility), in ``Asia/Bangkok``;
- ``priya``: member of the home project (views issues only), in UTC; her
  role lists only the members of the projects she can reach;
- ``omar``: member of the hidden project only, so Priya may not list him and
  the home project is hidden from him.

The home project has versions ``1.9`` (8 Dec) and ``2.0`` (20 Dec), an
undated version ``Backlog``, and ``Sprint 7`` (1 to 14 Dec). Each test adds
the issues it needs with :func:`dated`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from tests.factories.lookups import ClosedStatusFactory
from tests.factories.user import UserFactory
from tests.integration.calendar_world import member
from tests.integration.link_graph_helpers import World, build_world

#: The fixed "now" of every timeline test.
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)

_issues = IssueService()


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class TimelineWorld:
    world: World
    alex: User
    priya: User
    omar: User
    v19: Version
    v20: Version
    backlog: Version
    sprint: Sprint
    closed_status_id: int

    @property
    def home(self) -> Project:
        return self.world.home

    @property
    def admin(self) -> User:
        return self.world.admin


async def build_timeline_world(db: AsyncSession, prefix: str) -> TimelineWorld:
    """The world of the module docstring; *prefix* keeps keys and logins unique per test module."""
    world = await build_world(db, prefix)
    low = prefix.lower()
    alex = UserFactory.build(login=f"{low}_alex", display_name="Alex Tan", status="active", timezone="Asia/Bangkok")
    priya = UserFactory.build(login=f"{low}_priya", display_name="Priya Shah", status="active", timezone="UTC")
    omar = UserFactory.build(login=f"{low}_omar", display_name="Omar Haddad", status="active")
    closed = ClosedStatusFactory.build(name=f"{prefix} Closed", position=9)
    db.add_all([alex, priya, omar, closed])
    await db.flush()
    await member(db, alex, world.home, ["view_issues", "edit_issues", "add_issues"])
    await member(db, priya, world.home, ["view_issues"], users_visibility="members_of_visible_projects")
    await member(db, omar, world.hidden, ["view_issues", "edit_issues"])
    v19 = Version(project_id=world.home.id, name="1.9", status="open", effective_date=dec(8))
    v20 = Version(project_id=world.home.id, name="2.0", status="open", effective_date=dec(20))
    backlog = Version(project_id=world.home.id, name="Backlog", status="open")
    sprint = Sprint(project_id=world.home.id, name="Sprint 7", status="active", start_date=dec(1), end_date=dec(14))
    db.add_all([v19, v20, backlog, sprint])
    await db.commit()
    return TimelineWorld(world, alex, priya, omar, v19, v20, backlog, sprint, closed.id)


async def dated(
    db: AsyncSession,
    tw: TimelineWorld,
    subject: str,
    start: date | None,
    due: date | None,
    *,
    assignee: User | None = None,
    private: bool = False,
    parent: Issue | None = None,
    **fields: object,
) -> Issue:
    """An issue of the home project created by the admin through ``IssueService`` (parents get derived dates)."""
    created = await _issues.create(
        db,
        tw.home,
        IssueCreate(
            project_key=tw.home.key,
            tracker_id=tw.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            assigned_to_id=assignee.id if assignee else None,
            is_private=private,
            parent_id=parent.id if parent else None,
            **fields,  # type: ignore[arg-type]
        ),
        tw.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def precedes(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0) -> None:
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def close(db: AsyncSession, tw: TimelineWorld, issue: Issue) -> None:
    issue.status_id = tw.closed_status_id
    await db.commit()


async def bulk_issues(db: AsyncSession, tw: TimelineWorld, like: Issue, count: int, *, start: int = 1000) -> list[int]:
    """*count* dated issues inserted in one statement (subjects ``Bulk <n>``); their ids."""
    rows = [
        {
            "project_id": tw.home.id,
            "project_key": tw.home.key,
            "sequence_number": start + n,
            "tracker_id": tw.world.tracker_id,
            "status_id": like.status_id,
            "priority_id": like.priority_id,
            "author_id": tw.admin.id,
            "subject": f"Bulk {n}",
            "start_date": date(2026, 1 + n % 12, 1 + n % 20),
            "due_date": date(2026, 1 + n % 12, 5 + n % 20),
            "fixed_version_id": tw.v20.id if n % 2 else None,
            "assigned_to_id": tw.alex.id if n % 3 else None,
        }
        for n in range(count)
    ]
    result = await db.execute(insert(Issue).returning(Issue.id), rows)
    ids = list(result.scalars())
    await db.commit()
    return ids
