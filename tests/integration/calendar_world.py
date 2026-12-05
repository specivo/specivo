"""Shared setup for the calendar items tests: people, a project with dated issues, plans and a recurring pattern.

Not a test module: the service, REST and MCP calendar tests import it so they
read the same world. "Now" is fixed at :data:`NOW` (2026-12-02T18:00Z), when
it is already 3 December in Bangkok and still 2 December in UTC.

People (all non-admin but the admin):

- ``alex``: member of the home project (views and edits, default
  visibility), in ``Asia/Bangkok``; most issues are assigned to Alex;
- ``priya``: member of the home project (views issues), in UTC; her role
  lists only the members of the projects she can reach;
- ``omar``: member of the hidden project only, so Priya may not list him.

The home project has version ``1.4.0`` (1 Dec), sprint ``Sprint 12``
(30 Nov to 4 Dec), a weekly pattern on Mondays in ``Asia/Bangkok`` assigned
to Alex (14 Dec skipped, 21 Dec already generated as an issue) and a
private pattern nobody but the admin may see.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.relation import IssueRelation
from specivo.models.role import Role
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.issue import IssueCreate
from specivo.services import calendar_service
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.lookups import ClosedStatusFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world

#: The fixed "now" of every calendar test.
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
BANGKOK = ZoneInfo("Asia/Bangkok")
#: The subject of Alex's private issue: it must never reach Priya.
SECRET = "Quiet harbour plan"
#: The subject of the private pattern: it must never reach Alex or Priya.
SECRET_PATTERN = "Confidential payroll run"
#: The subject of the hidden predecessor.
HIDDEN_PRED = "Sealed vendor contract"

_issues = IssueService()


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class CalendarWorld:
    world: World
    alex: User
    priya: User
    omar: User
    version: Version
    sprint: Sprint
    pattern: RecurringPattern
    private_pattern: RecurringPattern
    issues: dict[str, Issue] = field(default_factory=dict)
    closed_status_id: int = 0

    @property
    def home(self) -> Project:
        return self.world.home

    def key(self, name: str) -> str:
        return self.issues[name].display_key


@pytest.fixture
def frozen_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Make :data:`NOW` the calendar's "now" (for the REST and MCP calls that take no ``now``)."""
    monkeypatch.setattr(calendar_service, "utc_now", lambda: NOW)
    return NOW


async def member(
    db: AsyncSession,
    user: User,
    project: Project,
    permissions: list[str],
    *,
    issues_visibility: str = "default",
    users_visibility: str = "all",
) -> None:
    role = Role(
        name=f"role-{project.key}-{user.login}",
        permissions=permissions,
        builtin=0,
        issues_visibility=issues_visibility,
        users_visibility=users_visibility,
    )
    db.add(role)
    await db.flush()
    row = Member(user_id=user.id, project_id=project.id)
    db.add(row)
    await db.flush()
    db.add(MemberRole(member_id=row.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)


async def dated(
    db: AsyncSession,
    cw: CalendarWorld,
    subject: str,
    start: date | None,
    due: date | None,
    *,
    assignee: User | None = None,
    project: Project | None = None,
    private: bool = False,
    **fields: object,
) -> Issue:
    project = project or cw.home
    created = await _issues.create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=cw.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            assigned_to_id=assignee.id if assignee else None,
            is_private=private,
            **fields,  # type: ignore[arg-type]
        ),
        cw.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def precedes(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0) -> None:
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def close(db: AsyncSession, cw: CalendarWorld, issue: Issue) -> None:
    issue.status_id = cw.closed_status_id
    await db.commit()


def weekly_pattern(cw_world: World, home: Project, **fields: object) -> RecurringPattern:
    return RecurringPattern(
        project_id=home.id,
        author_id=cw_world.admin.id,
        name=str(fields["template_subject"]),
        template_tracker_id=cw_world.tracker_id,
        freq="weekly",
        byday=["MO"],
        # 06:00 in Bangkok is 23:00 UTC the day before: the item's day must be the Bangkok one.
        dtstart=datetime(2026, 11, 30, 6, 0, tzinfo=BANGKOK),
        timezone="Asia/Bangkok",
        **fields,
    )


async def build_calendar_world(db: AsyncSession, prefix: str) -> CalendarWorld:
    """The world of the module docstring; *prefix* keeps keys and logins unique per test module."""
    world = await build_world(db, prefix)
    low = prefix.lower()
    alex = UserFactory.build(login=f"{low}_alex", status="active", timezone="Asia/Bangkok")
    priya = UserFactory.build(login=f"{low}_priya", status="active", timezone="UTC")
    omar = UserFactory.build(login=f"{low}_omar", status="active")
    closed = ClosedStatusFactory.build(name=f"{prefix} Closed", position=9)
    db.add_all([alex, priya, omar, closed])
    await db.flush()
    await member(db, alex, world.home, ["view_issues", "edit_issues", "add_issues"])
    await member(db, priya, world.home, ["view_issues"], users_visibility="members_of_visible_projects")
    await member(db, omar, world.hidden, ["view_issues"])
    version = Version(project_id=world.home.id, name="1.4.0", status="open", effective_date=dec(1))
    sprint = Sprint(
        project_id=world.home.id, name="Sprint 12", status="active", start_date=date(2026, 11, 30), end_date=dec(4)
    )
    pattern = weekly_pattern(world, world.home, template_subject="Weekly report", template_assigned_to_id=alex.id)
    secret = weekly_pattern(world, world.home, template_subject=SECRET_PATTERN, is_private=True)
    db.add_all([version, sprint, pattern, secret])
    await db.commit()
    cw = CalendarWorld(world, alex, priya, omar, version, sprint, pattern, secret, closed_status_id=closed.id)
    await _issues_of(db, cw)
    await _occurrences_of(db, cw)
    return cw


async def _issues_of(db: AsyncSession, cw: CalendarWorld) -> None:
    alex, priya = cw.alex, cw.priya
    made = cw.issues
    made["late_for_version"] = await dated(
        db, cw, "Export invoices as CSV", None, dec(5), assignee=alex, fixed_version_id=cw.version.id
    )
    made["on_version_date"] = await dated(
        db, cw, "Ship on the version date", None, dec(1), assignee=alex, fixed_version_id=cw.version.id
    )
    made["span"] = await dated(db, cw, "Payment retries", dec(4), dec(9), assignee=alex)
    made["private"] = await dated(db, cw, SECRET, None, dec(4), assignee=alex, private=True)
    made["closed"] = await dated(db, cw, "Old cleanup", None, dec(4), assignee=alex)
    await close(db, cw, made["closed"])
    made["due_dec_2"] = await dated(db, cw, "Due on the second", None, dec(2), assignee=priya)
    made["predecessor"] = await dated(db, cw, "Lay the foundation", dec(1), dec(6), assignee=priya)
    made["successor"] = await dated(db, cw, "Raise the walls", dec(5), dec(8), assignee=alex)
    await precedes(db, made["predecessor"], made["successor"], 0)
    made["hidden_pred"] = await dated(db, cw, HIDDEN_PRED, None, dec(10), private=True)
    made["after_hidden"] = await dated(db, cw, "Open the office", dec(6), dec(7), assignee=priya)
    await precedes(db, made["hidden_pred"], made["after_hidden"], 0)
    made["late_for_sprint"] = await dated(db, cw, "Sprint stretch", None, dec(6), assignee=alex, sprint_id=cw.sprint.id)
    made["long_overdue"] = await dated(db, cw, "Renew the domain", None, date(2026, 11, 28), assignee=alex)


async def _occurrences_of(db: AsyncSession, cw: CalendarWorld) -> None:
    """Skip the 14 Dec occurrence and generate the 21 Dec one as an issue assigned to Alex."""
    service = RecurringPatternService()
    found = await service.upcoming_occurrences(db, cw.pattern, NOW, NOW + timedelta(days=30))
    by_day = {occ.astimezone(BANGKOK).date(): occ for occ in found}
    db.add(RecurrenceException(recurring_pattern_id=cw.pattern.id, occurrence_at=by_day[dec(14)], kind="skip"))
    await db.commit()
    generated = await _issues.create(
        db,
        cw.home,
        IssueCreate(
            project_key=cw.home.key,
            tracker_id=cw.world.tracker_id,
            subject="Weekly report",
            due_date=dec(21),
            assigned_to_id=cw.alex.id,
        ),
        cw.world.admin,
        recurring_pattern_id=cw.pattern.id,
        original_occurrence_at=by_day[dec(21)],
    )
    await db.commit()
    cw.issues["generated"] = generated
