"""Notifications of an agent working for a person follow the agent's reads: never more than the person.

World: a private project ``NBA`` with two roles, ``Reader`` (``view_issues``,
``issues_visibility = 'default'``) and ``Note reader`` (the same plus
``view_private_notes``). In it:

- ``actor``, a ``Note reader`` member who makes the changes;
- ``dana``, a ``Reader`` member, and ``scribe``, her agent, a ``Note reader``
  member: its own role reads private notes, its person's does not;
- ``nora``, a ``Note reader`` member, and ``clerk``, her agent, a
  ``Note reader`` member.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services.domain_events import IssueEvent, IssueSnapshot
from specivo.services.issue_service import IssueService
from specivo.services.notification_writer import write_for_event
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@dataclass
class World:
    project: Project
    users: dict[str, User]
    lookups: dict[str, int]

    def id(self, name: str) -> int:
        return self.users[name].id

    def ids(self, *names: str) -> set[int]:
        return {self.users[name].id for name in names}


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> None:
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="NBA Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="NBA Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="NBA Normal")
    project = ProjectFactory.build(key="NBA", identifier="nba", is_public=False)
    reader = Role(name="NBA Reader", permissions=["view_issues"], builtin=0, issues_visibility="default")
    noter = Role(
        name="NBA Note reader",
        permissions=["view_issues", "view_private_notes"],
        builtin=0,
        issues_visibility="default",
    )
    db.add_all([tracker, priority, project, reader, noter])
    await db.flush()

    users: dict[str, User] = {
        name: UserFactory.build(login=f"nba_{name}", status="active") for name in ("actor", "dana", "nora")
    }
    db.add_all(users.values())
    await db.flush()
    for name, person in (("scribe", "dana"), ("clerk", "nora")):
        users[name] = ServiceAccountFactory.build(login=f"nba_{name}", status="active", works_for_id=users[person].id)
        db.add(users[name])
    await db.flush()
    for name, role in (("actor", noter), ("dana", reader), ("nora", noter), ("scribe", noter), ("clerk", noter)):
        await _member(db, project, users[name], role)
    await db.commit()
    clear_role_cache(db)
    lookups = {"tracker_id": tracker.id, "status_id": status.id, "priority_id": priority.id}
    return World(project, users, lookups)


async def _issue(db: AsyncSession, w: World, *, private: bool, author: str = "actor", **fields: object) -> Issue:
    issue: Issue = IssueFactory.build(
        project_id=w.project.id,
        project_key=w.project.key,
        subject="NBA harbour plan",
        is_private=private,
        author_id=w.id(author),
        **w.lookups,
        **fields,
    )
    db.add(issue)
    await db.flush()
    return issue


async def _watch(db: AsyncSession, w: World, issue: Issue, *names: str) -> None:
    db.add_all([Watcher(issue_id=issue.id, user_id=w.id(name)) for name in names])
    await db.commit()


async def _notified(db: AsyncSession, issue: Issue) -> set[int]:
    rows = await db.execute(select(Notification.user_id).where(Notification.issue_id == issue.id))
    return set(rows.scalars().all())


async def test_an_agent_gets_no_private_note_its_person_may_not_read(db_session: AsyncSession, world: World) -> None:
    issue = await _issue(db_session, world, private=False)
    await _watch(db_session, world, issue, "dana", "scribe", "nora", "clerk")
    journal = Journal(
        issue_id=issue.id,
        project_id=world.project.id,
        user_id=world.id("actor"),
        notes="NBA private note",
        is_private=True,
        sequence=1,
    )
    db_session.add(journal)
    await db_session.flush()

    await write_for_event(db_session, IssueEvent("commented", issue, world.users["actor"], journal))
    await db_session.commit()

    # scribe sees the issue and its own role reads private notes, but dana's does not.
    assert await _notified(db_session, issue) == world.ids("nora", "clerk")


async def test_a_private_issue_an_agent_creates_for_its_person_reaches_both(
    db_session: AsyncSession, world: World
) -> None:
    """The person owns an issue created for them, and the agent's authorship counts for that person."""
    scribe = world.users["scribe"]
    issue = await _issue(
        db_session,
        world,
        private=True,
        author="scribe",
        on_behalf_of_id=world.id("dana"),
        assigned_to_id=world.id("dana"),
    )
    await db_session.commit()

    await write_for_event(db_session, IssueEvent("created", issue, scribe))
    await db_session.commit()
    # The usual rule for a new issue: its assignee, unless they wrote it.
    assert await _notified(db_session, issue) == world.ids("dana")

    viewers = await IssueService().users_who_can_view(db_session, issue, list(world.ids("scribe", "dana", "nora")))
    assert {u.id for u in viewers} == world.ids("scribe", "dana")

    await _watch(db_session, world, issue, "scribe", "nora")
    details = (("attr", "status_id", "1", "2"),)
    await write_for_event(
        db_session, IssueEvent("updated", issue, world.users["actor"], None, IssueSnapshot.of(issue), details)
    )
    await db_session.commit()
    assert await _notified(db_session, issue) == world.ids("dana", "scribe")
