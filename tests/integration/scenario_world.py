"""The scenario of the calendar and scheduling verification: one project, a chain of issues and two readers.

Not a test module: the consistency, visibility and day-boundary tests import
it, so every surface (issue API, agenda over REST and MCP, calendar pages,
ICS feed, timeline) is read from the same data. Documented on the wiki page
Testing Conventions ("Calendar scenario fixture").

"Now" is :data:`NOW`, 2026-12-02T18:30Z: already 3 December in Bangkok, still
2 December in UTC. All dates are fixed.

People (neither is an administrator):

- ``alex``: language ``th``, time zone ``Asia/Bangkok``; edits issues, and
  the private issue is assigned to him, so he may see it;
- ``priya``: language ``en``, time zone ``UTC``; edits issues too, but may not
  see the private issue (default issue visibility).

The project ``ACME Platform`` has version ``1.4.0`` (2026-12-01), ``Sprint 12``
(2026-11-30 to 2026-12-04) and a weekly Monday pattern in ``Asia/Bangkok``.

The chain (calendar days, all in ``1.4.0`` except C), each issue keeping its
duration when it moves::

    A  Lay the foundation   2026-11-23 .. 2026-11-27
    B  Raise the walls      2026-11-28 .. 2026-11-30   follows A, delay 0
    C  Fit the roof         2026-12-03 .. 2026-12-05   follows B, delay 2, PRIVATE
    D  Paint the facade     2026-12-06 .. 2026-12-08   follows C, no delay

Also: a parent ``P`` (derived 2026-12-14 .. 2026-12-18) with children ``K1``
(14 to 16 December) and ``K2`` (17 to 18 December), and ``Q`` with only a due
date (2026-12-09).

The change under test is "move A's due date to 2026-12-02" (the owner's
dialog or the REST preview and apply): in the default ``push`` mode A ends
2026-12-02 and every follower moves five days, keeping its duration:
:data:`AFTER`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.relation import IssueRelation
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.models.version import Version
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from tests.factories.lookups import ClosedStatusFactory
from tests.factories.user import UserFactory
from tests.integration.calendar_world import member, weekly_pattern
from tests.integration.link_graph_helpers import World, build_world

#: The fixed "now" of the scenario tests.
NOW = datetime(2026, 12, 2, 18, 30, tzinfo=UTC)
#: The subject of the private issue in the chain: it must never reach Priya.
SECRET = "Fit the roof"
#: The rights Alex and Priya have in the project: they may edit, which is what rescheduling needs.
EDITING = ["view_issues", "add_issues", "edit_issues", "manage_issue_relations"]

Dates = tuple[date | None, date | None]


def dec(day: int) -> date:
    return date(2026, 12, day)


def nov(day: int) -> date:
    return date(2026, 11, day)


#: Start and due of each scenario issue before the change.
BEFORE: dict[str, Dates] = {
    "a": (nov(23), nov(27)),
    "b": (nov(28), nov(30)),
    "c": (dec(3), dec(5)),
    "d": (dec(6), dec(8)),
    "k1": (dec(14), dec(16)),
    "k2": (dec(17), dec(18)),
    "p": (dec(14), dec(18)),
    "q": (None, dec(9)),
}
#: The same after "A's due date moves to 2 December" in push mode: A's start stays, every follower moves 5 days.
AFTER: dict[str, Dates] = {
    **BEFORE,
    "a": (nov(23), dec(2)),
    "b": (dec(3), dec(5)),
    "c": (dec(8), dec(10)),
    "d": (dec(11), dec(13)),
}
#: Issues that follow the chain.
CHAIN = ("a", "b", "c", "d")

_issues = IssueService()


@dataclass
class Scenario:
    world: World
    alex: User
    priya: User
    version: Version
    sprint: Sprint
    pattern: RecurringPattern
    closed_status_id: int
    issues: dict[str, Issue] = field(default_factory=dict)
    #: The key and id of each issue by name, noted when it is added (the rows expire after a refused write).
    refs: dict[str, str] = field(default_factory=dict)
    ids: dict[str, int] = field(default_factory=dict)

    def add(self, name: str, created: Issue) -> Issue:
        """Remember *created* under *name*, with its key."""
        self.issues[name] = created
        self.refs[name] = created.display_key
        self.ids[name] = created.id
        return created

    @property
    def home(self) -> Project:
        return self.world.home

    def key(self, name: str) -> str:
        return self.refs[name]


async def issue(
    db: AsyncSession,
    sc: Scenario,
    subject: str,
    start: date | None,
    due: date | None,
    *,
    assignee: User | None = None,
    private: bool = False,
    parent: Issue | None = None,
    **fields: object,
) -> Issue:
    """Create an issue of the home project as the admin (the creator's rights do not matter to the readers)."""
    created = await _issues.create(
        db,
        sc.home,
        IssueCreate(
            project_key=sc.home.key,
            tracker_id=sc.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            assigned_to_id=assignee.id if assignee else None,
            is_private=private,
            parent_id=parent.id if parent else None,
            **fields,  # type: ignore[arg-type]
        ),
        sc.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def follows(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None) -> None:
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def build_scenario(db: AsyncSession, prefix: str) -> Scenario:
    """The data of the module docstring; *prefix* keeps project keys and logins unique per test module."""
    world = await build_world(db, prefix)
    low = prefix.lower()
    alex = UserFactory.build(
        login=f"{low}_alex", display_name="Alex Tan", status="active", timezone="Asia/Bangkok", language="th"
    )
    priya = UserFactory.build(
        login=f"{low}_priya", display_name="Priya Shah", status="active", timezone="UTC", language="en"
    )
    closed = ClosedStatusFactory.build(name=f"{prefix} Closed", position=9)
    db.add_all([alex, priya, closed])
    await db.flush()
    world.home.name = "ACME Platform"
    await member(db, alex, world.home, EDITING, users_visibility="members_of_visible_projects")
    await member(db, priya, world.home, EDITING, users_visibility="members_of_visible_projects")
    version = Version(project_id=world.home.id, name="1.4.0", status="open", effective_date=dec(1))
    sprint = Sprint(project_id=world.home.id, name="Sprint 12", status="active", start_date=nov(30), end_date=dec(4))
    pattern = weekly_pattern(world, world.home, template_subject="Weekly report", template_assigned_to_id=alex.id)
    db.add_all([version, sprint, pattern])
    await db.commit()
    sc = Scenario(world, alex, priya, version, sprint, pattern, closed.id)
    await _chain(db, sc)
    await _parent_and_loose(db, sc)
    return sc


async def _chain(db: AsyncSession, sc: Scenario) -> None:
    made = {
        "a": sc.add(
            "a",
            await issue(db, sc, "Lay the foundation", *BEFORE["a"], assignee=sc.alex, fixed_version_id=sc.version.id),
        ),
        "b": sc.add(
            "b", await issue(db, sc, "Raise the walls", *BEFORE["b"], assignee=sc.alex, fixed_version_id=sc.version.id)
        ),
        "c": sc.add("c", await issue(db, sc, SECRET, *BEFORE["c"], assignee=sc.alex, private=True)),
        "d": sc.add("d", await issue(db, sc, "Paint the facade", *BEFORE["d"], assignee=sc.priya)),
    }
    await follows(db, made["a"], made["b"], 0)
    await follows(db, made["b"], made["c"], 2)
    await follows(db, made["c"], made["d"], None)


async def _parent_and_loose(db: AsyncSession, sc: Scenario) -> None:
    parent = sc.add("p", await issue(db, sc, "Prepare the launch", None, None, assignee=sc.alex))
    sc.add("k1", await issue(db, sc, "Book the venue", *BEFORE["k1"], assignee=sc.alex, parent=parent))
    sc.add("k2", await issue(db, sc, "Print the leaflets", *BEFORE["k2"], assignee=sc.priya, parent=parent))
    sc.add("q", await issue(db, sc, "Renew the licence", *BEFORE["q"], assignee=sc.alex))


__all__ = ["AFTER", "BEFORE", "CHAIN", "NOW", "SECRET", "Scenario", "build_scenario", "dec", "issue", "nov"]
