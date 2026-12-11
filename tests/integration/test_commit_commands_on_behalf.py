"""Commit commands from a service account's address: the agent acts under its own principal.

A coding agent's committer address can be verified on its service account, so
``Fixes KEY-1`` and ``KEY-1 @2h`` in its commits run as that account. An agent
working for a person needs that person to be able to make the change too (the
"on behalf of" guard and the person's workflow), as through its API key: a
refused command changes nothing and reports why, and while the person is not
active every command of the commit is refused. The history of a move names the
person. An autonomous agent acts with its own roles, and people's commits are
unchanged.

The world: one private project with a transition ``New`` to ``Fixed`` for the
``Agent`` role only. People: ``pat`` (``Agent``: may fix and log time),
``rex`` (``Reporter``: may edit and log time, but has no transition), ``vic``
(``Viewer``: may only view) and ``gus`` (``Agent``, locked). Service
accounts, each ``Agent`` with a verified address: ``for_pat``, ``for_rex``,
``for_vic``, ``for_gus`` work for that person, ``loner`` for nobody.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.time_entry import ActiveTimer, TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.models.workflow import WorkflowTransition
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from specivo.services.repository_hooks import process_delivery
from specivo.services.workflow_service import WorkflowService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import DoneStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.fixtures.forge_hooks import commit, hook_path, make_integration, push_payload, signed_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

REFUSED = "refused:on_behalf_of_not_permitted"
INACTIVE = "refused:on_behalf_of_inactive"

_ROLES = {
    "Agent": ["view_issues", "edit_issues", "log_time", "view_time_entries"],
    "Reporter": ["view_issues", "edit_issues", "log_time", "view_time_entries"],
    "Viewer": ["view_issues"],
}
#: Person: (role, status).
_PEOPLE = {
    "pat": ("Agent", "active"),
    "rex": ("Reporter", "active"),
    "vic": ("Viewer", "active"),
    "gus": ("Agent", "locked"),
}
#: Agent: the person it works for (None: autonomous). Every agent holds the ``Agent`` role.
_AGENTS = {"for_pat": "pat", "for_rex": "rex", "for_vic": "vic", "for_gus": "gus", "loner": None}


def email(name: str) -> str:
    return f"{name.replace('_', '-')}@agents.example.com"


@dataclass
class World:
    project: Project
    new: IssueStatus
    fixed: IssueStatus
    issue: Issue
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)

    def user(self, name: str) -> User:
        return self.users[name]


async def _join(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    tracker, priority = TrackerFactory.build(name="Obo Task"), PriorityFactory.build(name="Obo Normal")
    new, fixed = StatusFactory.build(name="Obo New"), DoneStatusFactory.build(name="Obo Fixed")
    activity = TimeEntryActivityFactory.build(name="Obo Development", is_default=True, active=True)
    project = ProjectFactory.build(key="OBO", identifier="obo", name="On behalf", is_public=False)
    db.add_all([tracker, priority, new, fixed, activity, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    roles = {name: Role(name=f"Obo {name}", permissions=perms, builtin=0) for name, perms in _ROLES.items()}
    db.add_all(roles.values())
    await db.flush()
    db.add(
        WorkflowTransition(
            tracker_id=tracker.id, role_id=roles["Agent"].id, old_status_id=new.id, new_status_id=fixed.id
        )
    )
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=new.id,
        priority_id=priority.id,
        subject="Login fails",
    )
    w = World(project, new, fixed, issue)
    for name, (role_name, status) in _PEOPLE.items():
        person = UserFactory.build(login=f"obo_{name}", email=email(name), email_verified_at=utcnow(), status="active")
        db.add(person)
        await db.flush()
        await _join(db, person, project, roles[role_name])
        person.status = status
        w.users[name] = person
    issue.author_id = w.user("pat").id
    db.add(issue)
    for name, works_for in _AGENTS.items():
        account = ServiceAccountFactory.build(
            login=f"obo_{name}",
            email=email(name),
            email_verified_at=utcnow(),
            status="active",
            works_for_id=w.user(works_for).id if works_for else None,
        )
        db.add(account)
        await db.flush()
        await _join(db, account, project, roles["Agent"])
        w.users[name] = account
        _key, raw = await ApiKeyService().create_key(db, account.id, f"obo-{name}", check_scope_access=False)
        w.keys[name] = raw
    await db.commit()
    clear_role_cache(db)
    await WorkflowService().invalidate_cache()
    return w


@pytest.fixture
def queued(monkeypatch) -> list[int]:
    calls: list[int] = []

    def _record(ids):
        calls.extend(ids)
        return len(calls)

    monkeypatch.setattr("specivo.hooks.router.queue_processing", _record)
    return calls


async def _push(
    client, db: AsyncSession, w: World, author: str, message: str, queued: list[int], *, branch: str = "main"
) -> str:
    integration = await make_integration(
        db,
        w.project,
        settings={"commands_enabled": True, "time_logging_enabled": True, "fixing_status_id": w.fixed.id},
    )
    payload = push_payload(integration.provider, [commit(author, message, email=email(author))], branch=branch)
    body = json.dumps(payload).encode()
    headers = signed_headers(integration.provider, body, delivery=str(uuid.uuid4()))
    resp = await client.post(hook_path(integration), content=body, headers=headers)
    assert resp.status_code == 202, resp.text
    result = await process_delivery(db, queued[-1])
    await db.commit()
    assert result is not None
    return result.detail or ""


async def _stored(db: AsyncSession, w: World) -> Issue:
    issue = await db.scalar(select(Issue).where(Issue.id == w.issue.id).execution_options(populate_existing=True))
    assert issue is not None
    return issue


async def _entries(db: AsyncSession, w: World) -> list[tuple[int, Decimal]]:
    rows = await db.scalars(select(TimeEntry).where(TimeEntry.issue_id == w.issue.id))
    return [(e.user_id, e.hours) for e in rows]


async def _journals(db: AsyncSession, w: World) -> list[Journal]:
    return list(await db.scalars(select(Journal).where(Journal.issue_id == w.issue.id).order_by(Journal.id)))


async def _refusals(db: AsyncSession, actor: User) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == actor.id, SecurityAuditLog.event_type == "on_behalf_of_refused"
    )
    return list(await db.scalars(stmt))


class TestFixes:
    async def test_an_agent_whose_person_may_not_close_leaves_the_issue(self, client, db_session, world, queued):
        """``rex`` may edit but has no transition: the agent's own role has one, the person's workflow refuses."""
        w = world
        detail = await _push(client, db_session, w, "for_rex", "Fixes OBO-1", queued)

        assert f"OBO-1 fixes: {REFUSED}" in detail
        issue = await _stored(db_session, w)
        assert (issue.status_id, issue.lock_version) == (w.new.id, w.issue.lock_version)
        # Only the ``$git`` link journal: no status change, no on-behalf entry.
        assert all(j.user_id != w.user("for_rex").id for j in await _journals(db_session, w))
        [row] = await _refusals(db_session, w.user("for_rex"))
        assert row.details["reason"] == "on_behalf_of_not_permitted"
        assert row.details["on_behalf_of"] == w.user("rex").id
        assert row.permission == "edit_issues"

    async def test_an_agent_whose_person_may_not_edit_leaves_the_issue(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "for_vic", "Fixes OBO-1", queued)

        assert f"OBO-1 fixes: {REFUSED}" in detail
        assert (await _stored(db_session, w)).status_id == w.new.id

    async def test_a_private_issue_the_person_cannot_see_is_hidden_before_its_state(
        self, client, db_session, world, queued
    ):
        """The agent wrote the private issue (for nobody) and is its assignee; ``pat`` cannot see it.

        So the agent does not see it either: the issue is not visible, its state is not reported.
        """
        w = world
        issue = await _stored(db_session, w)
        agent = w.user("for_pat").id
        issue.is_private, issue.author_id, issue.assigned_to_id, issue.status_id = True, agent, agent, w.fixed.id
        await db_session.commit()

        detail = await _push(client, db_session, w, "for_pat", "Fixes OBO-1", queued)

        assert "OBO-1 fixes: issue_not_visible" in detail and "already" not in detail
        assert all(j.user_id != w.user("for_pat").id for j in await _journals(db_session, w))

    async def test_an_agent_whose_person_may_moves_it_on_their_behalf(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "for_pat", "Fixes OBO-1", queued)

        assert "OBO-1 fixes: moved" in detail
        assert (await _stored(db_session, w)).status_id == w.fixed.id
        [move] = [j for j in await _journals(db_session, w) if j.user_id == w.user("for_pat").id]
        assert move.on_behalf_of_id == w.user("pat").id
        assert await _refusals(db_session, w.user("for_pat")) == []

    async def test_an_autonomous_agent_acts_with_its_own_roles(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "loner", "Fixes OBO-1 @1h", queued)

        assert "OBO-1 fixes: moved" in detail and "OBO-1 time: logged" in detail
        assert (await _stored(db_session, w)).status_id == w.fixed.id
        [move] = [j for j in await _journals(db_session, w) if j.user_id == w.user("loner").id]
        assert move.on_behalf_of_id is None
        assert await _entries(db_session, w) == [(w.user("loner").id, Decimal("1.00"))]

    @pytest.mark.parametrize(("author", "moves"), [("pat", True), ("rex", False)])
    async def test_peoples_commits_are_unchanged(self, client, db_session, world, queued, author, moves):
        """A person's commit runs with their own roles and workflow, and the history names nobody else."""
        w = world
        detail = await _push(client, db_session, w, author, "Fixes OBO-1 @2h", queued)

        assert ("OBO-1 fixes: moved" in detail) is moves
        if not moves:
            assert "OBO-1 fixes: transition_not_allowed" in detail
        assert (await _stored(db_session, w)).status_id == (w.fixed.id if moves else w.new.id)
        assert await _entries(db_session, w) == [(w.user(author).id, Decimal("2.00"))]
        mine = [j for j in await _journals(db_session, w) if j.user_id == w.user(author).id]
        assert len(mine) == (1 if moves else 0)
        assert all(j.on_behalf_of_id is None for j in mine)


class TestTime:
    async def test_an_agent_whose_person_may_not_log_time_logs_nothing(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "for_vic", "OBO-1 @2h", queued)

        assert f"OBO-1 time: {REFUSED}" in detail
        assert await _entries(db_session, w) == []
        [row] = await _refusals(db_session, w.user("for_vic"))
        assert row.permission == "log_time" and row.details["on_behalf_of"] == w.user("vic").id

    async def test_an_agent_whose_person_may_logs_its_time(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "for_pat", "OBO-1 @2h", queued)

        assert "OBO-1 time: logged" in detail
        assert await _entries(db_session, w) == [(w.user("for_pat").id, Decimal("2.00"))]

    async def test_commit_time_records_its_source_and_the_person(self, client, db_session, world, queued):
        """A commit's time says it came from a commit, and an agent's records the person it worked for."""
        w = world
        integration = await make_integration(
            db_session, w.project, settings={"commands_enabled": True, "time_logging_enabled": True}
        )
        commits = [commit(who, msg, email=email(who)) for who, msg in (("for_pat", "OBO-1 @2h"), ("pat", "OBO-1 @1h"))]
        body = json.dumps(push_payload(integration.provider, commits)).encode()
        headers = signed_headers(integration.provider, body, delivery=str(uuid.uuid4()))
        assert (await client.post(hook_path(integration), content=body, headers=headers)).status_code == 202
        await process_delivery(db_session, queued[-1])
        await db_session.commit()

        rows = {
            e.user_id: e for e in await db_session.scalars(select(TimeEntry).where(TimeEntry.issue_id == w.issue.id))
        }
        agent, person = rows[w.user("for_pat").id], rows[w.user("pat").id]
        assert (agent.source, agent.on_behalf_of_id) == ("commit", w.user("pat").id)
        assert (person.source, person.on_behalf_of_id) == ("commit", None)

    async def test_an_agent_key_whose_person_may_not_log_time_is_refused(self, client, db_session, world):
        """The same guard on the REST create (``require_can_log``), which an agent's API key goes through."""
        w = world
        activity = await db_session.scalar(select(TimeEntryActivity).where(TimeEntryActivity.name == "Obo Development"))
        assert activity is not None
        payload = {"issue_id": w.issue.id, "activity_id": activity.id, "hours": 1, "spent_on": "2026-11-30"}
        for agent, expected in (("for_vic", 403), ("for_pat", 201)):
            resp = await client.post(
                f"/api/v1/projects/{w.project.key}/time-entries/",
                json=payload,
                headers={"Authorization": f"Bearer {w.keys[agent]}"},
            )
            assert resp.status_code == expected, resp.text
        assert await _entries(db_session, w) == [(w.user("for_pat").id, Decimal("1.00"))]


class TestTimers:
    """Starting and stopping a timer through an agent's key checks its person too (``require_can_log``)."""

    @staticmethod
    def _headers(w: World, agent: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {w.keys[agent]}"}

    @staticmethod
    async def _timers(db: AsyncSession, user: User) -> list[ActiveTimer]:
        return list(await db.scalars(select(ActiveTimer).where(ActiveTimer.user_id == user.id)))

    async def test_an_agent_whose_person_may_not_log_time_starts_no_timer(self, client, db_session, world):
        w = world
        resp = await client.post(
            "/api/v1/timer/start/",
            json={"project_id": w.project.id, "issue_id": w.issue.id},
            headers=self._headers(w, "for_vic"),
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
        assert await self._timers(db_session, w.user("for_vic")) == []

    async def test_a_timer_is_discarded_when_the_person_loses_log_time(self, client, db_session, world):
        w = world
        headers = self._headers(w, "for_pat")
        resp = await client.post(
            "/api/v1/timer/start/", json={"project_id": w.project.id, "issue_id": w.issue.id}, headers=headers
        )
        assert resp.status_code == 201, resp.text
        role = await db_session.scalar(select(Role).where(Role.name == "Obo Viewer"))
        member_role = await db_session.scalar(select(MemberRole).join(Member).where(Member.user_id == w.user("pat").id))
        assert role is not None and member_role is not None
        member_role.role_id = role.id
        await db_session.commit()
        clear_role_cache(db_session)
        activity = await db_session.scalar(select(TimeEntryActivity).where(TimeEntryActivity.name == "Obo Development"))
        assert activity is not None

        resp = await client.post("/api/v1/timer/stop/", json={"activity_id": activity.id}, headers=headers)

        assert resp.status_code == 403, resp.text
        assert "discarded" in resp.json()["errors"][0]["message"]
        assert await self._timers(db_session, w.user("for_pat")) == []
        assert await _entries(db_session, w) == []
        [row] = await _refusals(db_session, w.user("for_pat"))
        assert row.permission == "log_time" and row.details["on_behalf_of"] == w.user("pat").id


class TestInactivePerson:
    async def test_every_command_of_the_commit_is_refused(self, client, db_session, world, queued):
        w = world
        detail = await _push(client, db_session, w, "for_gus", "Fixes OBO-1 @2h", queued)

        assert f"OBO-1 fixes: {INACTIVE}" in detail and f"OBO-1 time: {INACTIVE}" in detail
        assert (await _stored(db_session, w)).status_id == w.new.id
        assert await _entries(db_session, w) == []
        assert all(j.user_id != w.user("for_gus").id for j in await _journals(db_session, w))
        rows = await _refusals(db_session, w.user("for_gus"))
        assert rows and {r.details["reason"] for r in rows} == {"on_behalf_of_inactive"}
        assert all(r.project_id is None and r.permission is None for r in rows)

    async def test_a_command_that_does_not_run_audits_nothing(self, client, db_session, world, queued):
        """``Fixes`` on another branch waits for the default branch: no refusal is recorded for it yet."""
        w = world
        detail = await _push(client, db_session, w, "for_gus", "Fixes OBO-1", queued, branch="feat/login")

        assert "OBO-1 fixes: not_default_branch" in detail
        assert await _refusals(db_session, w.user("for_gus")) == []
