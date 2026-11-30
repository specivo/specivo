"""Commit commands end to end: ``Fixes KEY-1`` moves the issue and ``KEY-1 @2h`` logs time, as the matched user.

Celery is not running here: the endpoint's queueing is replaced by a recorder
and the tests run ``process_delivery`` on the test session themselves.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.models.workflow import WorkflowTransition
from specivo.services.repository_hooks import process_delivery
from specivo.services.workflow_service import WorkflowService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import DoneStatusFactory, PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory
from tests.factories.user import UserFactory
from tests.fixtures.forge_hooks import commit, hook_path, make_integration, push_payload, signed_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DEV_EMAIL = "dev-commands@example.com"
COMMANDS = {"commands_enabled": True, "time_logging_enabled": True}


@dataclass
class World:
    project: Project
    tracker: Tracker
    new: IssueStatus
    fixed: IssueStatus
    issue: Issue
    dev: User
    role: Role


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    tracker, priority = TrackerFactory.build(), PriorityFactory.build()
    new, fixed = StatusFactory.build(name="Cmd New"), DoneStatusFactory.build(name="Cmd Fixed")
    activity = TimeEntryActivityFactory.build(name="Cmd Development", is_default=True, active=True)
    dev = UserFactory.build(
        login="cmd_dev", email=DEV_EMAIL, email_verified_at=utcnow(), status="active", timezone="Asia/Bangkok"
    )
    project = ProjectFactory.build(key="CMD", identifier="cmd", name="Commands", is_public=False)
    db_session.add_all([tracker, priority, new, fixed, activity, dev, project])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=new.id,
        priority_id=priority.id,
        author_id=dev.id,
        subject="Login fails",
    )
    role = Role(name="Cmd Developer", permissions=["view_issues", "edit_issues", "log_time", "view_time_entries"])
    db_session.add_all([issue, role])
    await db_session.flush()
    member = Member(user_id=dev.id, project_id=project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    return World(project, tracker, new, fixed, issue, dev, role)


@pytest.fixture
def queued(monkeypatch) -> list[int]:
    calls: list[int] = []

    def _record(ids):
        calls.extend(ids)
        return len(calls)

    monkeypatch.setattr("specivo.hooks.router.queue_processing", _record)
    return calls


async def _integration(db: AsyncSession, world: World, *, provider: str = "github", **settings):
    return await make_integration(
        db, world.project, provider=provider, settings={**COMMANDS, "fixing_status_id": world.fixed.id, **settings}
    )


async def _push(client, db, integration, commits, queued, *, branch="main", delivery=None):
    body = json.dumps(push_payload(integration.provider, commits, branch=branch)).encode()
    headers = signed_headers(integration.provider, body, delivery=delivery or str(uuid.uuid4()))
    resp = await client.post(hook_path(integration), content=body, headers=headers)
    assert resp.status_code == 202, resp.text
    result = await process_delivery(db, queued[-1])
    await db.commit()
    return result


async def _status(db: AsyncSession, issue: Issue) -> int:
    await db.refresh(issue)
    return issue.status_id


async def _entries(db: AsyncSession, issue: Issue) -> list[TimeEntry]:
    return list((await db.execute(select(TimeEntry).where(TimeEntry.issue_id == issue.id))).scalars().all())


class TestFixingKeyword:
    async def test_fixes_on_default_branch_moves_issue_as_matched_user(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("f1", "Fixes CMD-1", email=DEV_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.fixed.id
        assert "CMD-1 fixes: moved" in result.detail
        from specivo.models.journal import Journal

        journals = (await db_session.execute(select(Journal).where(Journal.issue_id == world.issue.id))).scalars()
        status_journal = [j for j in journals if j.notes and j.notes.startswith("Fixed in commit")]
        assert len(status_journal) == 1
        assert status_journal[0].user_id == world.dev.id

    async def test_fixes_queues_one_live_status_update(self, client, db_session, world, queued, realtime_recorder):
        from specivo.realtime.envelope import MessageType
        from specivo.realtime.events import issue_topic, project_topic

        integration = await _integration(db_session, world)
        realtime_recorder.flush()
        await _push(client, db_session, integration, [commit("f8", "Fixes CMD-1", email=DEV_EMAIL)], queued)

        updated = [e for e in realtime_recorder.flush() if e.type == MessageType.ISSUE_UPDATED]
        assert len(updated) == 1
        (event,) = updated
        assert event.topics == (project_topic(world.project.id), issue_topic(world.issue.id))
        assert "status_id" in event.payload["changed"]
        assert event.payload["status"] == {"from": world.new.id, "to": world.fixed.id}
        assert event.payload["actor_id"] == world.dev.id
        assert event.audience is not None
        assert event.audience.project_id == world.project.id
        assert event.audience.is_private is False

    async def test_fixes_on_a_feature_branch_does_nothing(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("f2", "Fixes CMD-1", email=DEV_EMAIL)], queued, branch="feat/x"
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert "not_default_branch" in result.detail

    async def test_matched_user_without_edit_issues(self, client, db_session, world, queued):
        world.role.permissions = ["view_issues", "log_time"]
        await db_session.commit()
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("f3", "Fixes CMD-1", email=DEV_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.new.id
        assert "missing_permission:edit_issues" in result.detail

    async def test_disallowed_transition(self, client, db_session, world, queued):
        other = Role(name="Cmd Other", permissions=["edit_issues"])
        db_session.add(other)
        await db_session.flush()
        db_session.add(
            WorkflowTransition(
                tracker_id=world.tracker.id,
                role_id=other.id,
                old_status_id=world.new.id,
                new_status_id=world.fixed.id,
            )
        )
        await db_session.commit()
        await WorkflowService().invalidate_cache()
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("f4", "Fixes CMD-1", email=DEV_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.new.id
        assert "transition_not_allowed" in result.detail

    async def test_no_matched_user(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("f5", "Fixes CMD-1", email="stranger@example.com")], queued
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert "no_matched_user" in result.detail

    async def test_commands_disabled(self, client, db_session, world, queued):
        integration = await _integration(db_session, world, commands_enabled=False, time_logging_enabled=False)
        result = await _push(
            client, db_session, integration, [commit("f6", "Fixes CMD-1 @2h", email=DEV_EMAIL)], queued
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert await _entries(db_session, world.issue) == []
        assert "commands_disabled" in result.detail

    async def test_redelivery_moves_once(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("f7", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued)
        world.issue.status_id = world.new.id  # someone reopens it
        await db_session.commit()
        await _push(client, db_session, integration, [c], queued)
        assert await _status(db_session, world.issue) == world.new.id


PROVIDERS = ["github", "gitlab", "gitea", "forgejo"]


class TestFixesWhenAKnownCommitReachesTheDefaultBranch:
    """``Fixes`` waits on a feature branch and runs once, when the same commit is pushed to the default branch."""

    @pytest.mark.parametrize("provider", PROVIDERS)
    async def test_merge_into_default_branch_moves_the_issue(self, client, db_session, world, queued, provider):
        integration = await _integration(db_session, world, provider=provider)
        c = commit(f"m1-{provider}", "Fixes CMD-1", email=DEV_EMAIL)
        first = await _push(client, db_session, integration, [c], queued, branch="feat/login")
        assert await _status(db_session, world.issue) == world.new.id
        assert "CMD-1 fixes: not_default_branch" in first.detail

        merged = await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.fixed.id
        assert "CMD-1 fixes: moved" in merged.detail
        assert "0 new link(s)" in merged.detail

        from specivo.models.journal import Journal

        journals = (await db_session.execute(select(Journal).where(Journal.issue_id == world.issue.id))).scalars()
        fixed = [j for j in journals if j.notes and j.notes.startswith("Fixed in commit")]
        assert [j.user_id for j in fixed] == [world.dev.id]

    async def test_the_command_runs_once_across_pushes_and_redeliveries(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("m2", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        await _push(client, db_session, integration, [c], queued, branch="main", delivery="merge-1")
        assert await _status(db_session, world.issue) == world.fixed.id

        world.issue.status_id = world.new.id  # someone reopens it
        await db_session.commit()
        # A redelivery with a new id, a force-push replay and the commit reaching main again.
        again = await _push(client, db_session, integration, [c], queued, branch="main", delivery="merge-2")
        await _push(client, db_session, integration, [c], queued, branch="main")
        await _push(client, db_session, integration, [c], queued, branch="feat/other")
        assert await _status(db_session, world.issue) == world.new.id
        assert "fixes" not in again.detail

    async def test_first_seen_on_default_branch_is_not_run_again(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("m3", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="main")
        world.issue.status_id = world.new.id
        await db_session.commit()
        await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.new.id

    async def test_a_refused_command_is_not_retried(self, client, db_session, world, queued):
        world.role.permissions = ["view_issues", "log_time"]
        await db_session.commit()
        integration = await _integration(db_session, world)
        c = commit("m4", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        refused = await _push(client, db_session, integration, [c], queued, branch="main")
        assert "CMD-1 fixes: missing_permission:edit_issues" in refused.detail

        world.role.permissions = ["view_issues", "edit_issues", "log_time"]
        await db_session.commit()
        again = await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.new.id
        assert "fixes" not in again.detail

    async def test_time_is_logged_once_at_first_sight(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("m5", "Fixes CMD-1 @1h", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        merged = await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.fixed.id
        assert [e.hours for e in await _entries(db_session, world.issue)] == [Decimal("1.00")]
        assert "time" not in merged.detail

    async def test_a_plain_reference_reaching_main_does_nothing(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("m6", "Refs CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        merged = await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.new.id
        assert "Commands" not in merged.detail

    async def test_a_detached_link_is_not_acted_on(self, client, db_session, world, queued):
        from specivo.models.repository import RepositoryCommit
        from specivo.services.repository_activity import ITEM_COMMIT, detach_item

        integration = await _integration(db_session, world)
        c = commit("m7", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        row = (await db_session.execute(select(RepositoryCommit).where(RepositoryCommit.sha == c["id"]))).scalar_one()
        await detach_item(db_session, world.issue, ITEM_COMMIT, row.id, actor=world.dev)
        await db_session.commit()

        await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.new.id

    async def test_commands_disabled_when_it_reaches_main(self, client, db_session, world, queued):
        integration = await _integration(db_session, world, commands_enabled=False, time_logging_enabled=False)
        c = commit("m8", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, branch="feat/login")
        merged = await _push(client, db_session, integration, [c], queued, branch="main")
        assert await _status(db_session, world.issue) == world.new.id
        assert "commands_disabled" in merged.detail

    async def test_known_commit_newly_reaching_main_among_new_ones(self, client, db_session, world, queued):
        """A merge push lists the feature commit and the merge commit; each issue moves once."""
        second = IssueFactory.build(
            project_id=world.project.id,
            project_key=world.project.key,
            sequence_number=2,
            tracker_id=world.tracker.id,
            status_id=world.new.id,
            priority_id=world.issue.priority_id,
            author_id=world.dev.id,
            subject="Logout fails",
        )
        db_session.add(second)
        await db_session.commit()
        integration = await _integration(db_session, world)
        feature = commit("m9", "Fixes CMD-1", email=DEV_EMAIL)
        await _push(client, db_session, integration, [feature], queued, branch="feat/login")
        merge = commit("m9-merge", "Merge branch feat/login, fixes CMD-2", email=DEV_EMAIL)
        result = await _push(client, db_session, integration, [feature, merge], queued, branch="main")
        assert await _status(db_session, world.issue) == world.fixed.id
        assert await _status(db_session, second) == world.fixed.id
        assert "CMD-1 fixes: moved" in result.detail
        assert "CMD-2 fixes: moved" in result.detail


class TestTimeLogging:
    async def test_time_entry_for_matched_user(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("t1", "CMD-1 @1h30m tidy the form", email=DEV_EMAIL)], queued
        )
        (entry,) = await _entries(db_session, world.issue)
        assert entry.user_id == world.dev.id
        assert entry.hours == Decimal("1.50")
        # Committed 2026-10-30T10:00+07:00, the user's timezone is Asia/Bangkok.
        assert entry.spent_on == date(2026, 10, 30)
        assert entry.comments.startswith("CMD-1 @1h30m tidy the form (")
        assert "CMD-1 time: logged" in result.detail

    async def test_time_on_any_branch(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        await _push(
            client, db_session, integration, [commit("t2", "CMD-1 @2h", email=DEV_EMAIL)], queued, branch="feat/x"
        )
        assert [e.hours for e in await _entries(db_session, world.issue)] == [Decimal("2.00")]

    async def test_redelivery_still_one_entry(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        c = commit("t3", "CMD-1 @2h", email=DEV_EMAIL)
        await _push(client, db_session, integration, [c], queued, delivery="first")
        await _push(client, db_session, integration, [c], queued, delivery="second")
        assert len(await _entries(db_session, world.issue)) == 1

    async def test_unverified_email_logs_nothing(self, client, db_session, world, queued):
        world.dev.email_verified_at = None
        await db_session.commit()
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("t4", "CMD-1 @2h", email=DEV_EMAIL)], queued)
        assert await _entries(db_session, world.issue) == []
        assert "no_matched_user" in result.detail

    async def test_without_log_time_permission(self, client, db_session, world, queued):
        world.role.permissions = ["view_issues", "edit_issues"]
        await db_session.commit()
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("t5", "CMD-1 @2h", email=DEV_EMAIL)], queued)
        assert await _entries(db_session, world.issue) == []
        assert "missing_permission:log_time" in result.detail

    async def test_time_logging_disabled(self, client, db_session, world, queued):
        integration = await _integration(db_session, world, time_logging_enabled=False)
        result = await _push(client, db_session, integration, [commit("t6", "CMD-1 @2h", email=DEV_EMAIL)], queued)
        assert await _entries(db_session, world.issue) == []
        assert "time_logging_disabled" in result.detail

    async def test_time_on_a_private_issue_is_hidden_like_any_entry(self, client, db_session, world, queued):
        """The commit author logs on their private issue; a teammate who cannot see it does not see the time."""
        from specivo.services.time_entry_service import TimeEntryService

        world.issue.is_private = True
        teammate = UserFactory.build(login="cmd_teammate", status="active")
        db_session.add(teammate)
        await db_session.flush()
        member = Member(user_id=teammate.id, project_id=world.project.id)
        db_session.add(member)
        await db_session.flush()
        db_session.add(MemberRole(member_id=member.id, role_id=world.role.id))
        await db_session.commit()
        integration = await _integration(db_session, world)
        await _push(client, db_session, integration, [commit("t8", "CMD-1 @2h", email=DEV_EMAIL)], queued)
        assert [e.hours for e in await _entries(db_session, world.issue)] == [Decimal("2.00")]

        service = TimeEntryService()
        assert (await service.list_for_project(db_session, world.project, teammate))[1] == 0
        assert (await service.list_for_project(db_session, world.project, world.dev))[1] == 1

    async def test_fix_and_time_in_one_commit(self, client, db_session, world, queued):
        integration = await _integration(db_session, world)
        await _push(client, db_session, integration, [commit("t7", "Fixes CMD-1 @45m", email=DEV_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.fixed.id
        assert [e.hours for e in await _entries(db_session, world.issue)] == [Decimal("0.75")]


ADMIN_EMAIL = "admin-commands@example.com"


class TestAdministratorAsMatchedUser:
    """An administrator matched by the commit email acts only with the roles of their own membership."""

    @pytest_asyncio.fixture
    async def admin(self, db_session: AsyncSession) -> User:
        admin = UserFactory.build(
            login="cmd_admin", email=ADMIN_EMAIL, email_verified_at=utcnow(), status="active", is_admin=True
        )
        db_session.add(admin)
        await db_session.commit()
        return admin

    async def _member(self, db: AsyncSession, world: World, admin: User, permissions: list[str]) -> Role:
        role = Role(name="Cmd Admin Role", permissions=permissions)
        db.add(role)
        await db.flush()
        member = Member(user_id=admin.id, project_id=world.project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
        await db.commit()
        return role

    async def _group_member(self, db: AsyncSession, world: World, admin: User, permissions: list[str]) -> Role:
        """Make *admin* a project member only through a user group holding a new role."""
        role = Role(name="Cmd Group Role", permissions=permissions)
        group = UserGroup(name="Cmd Release Team")
        db.add_all([role, group])
        await db.flush()
        db.add(UserGroupMember(group_id=group.id, user_id=admin.id))
        member = Member(group_id=group.id, project_id=world.project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
        await db.commit()
        return role

    async def _transition(self, db: AsyncSession, world: World, role: Role) -> None:
        db.add(
            WorkflowTransition(
                tracker_id=world.tracker.id, role_id=role.id, old_status_id=world.new.id, new_status_id=world.fixed.id
            )
        )
        await db.commit()
        await WorkflowService().invalidate_cache()

    async def test_without_membership_nothing_happens(self, client, db_session, world, queued, admin):
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("a1", "Fixes CMD-1 @2h", email=ADMIN_EMAIL)], queued
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert await _entries(db_session, world.issue) == []
        assert "CMD-1 fixes: no_membership" in result.detail
        assert "CMD-1 time: no_membership" in result.detail
        await db_session.refresh(admin)
        assert admin.is_admin

    async def test_member_role_without_the_transition_is_refused(self, client, db_session, world, queued, admin):
        await self._member(db_session, world, admin, ["view_issues", "edit_issues"])
        await self._transition(db_session, world, world.role)  # the workflow allows it to another role only
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("a2", "Fixes CMD-1", email=ADMIN_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.new.id
        assert "CMD-1 fixes: transition_not_allowed" in result.detail
        await db_session.refresh(admin)
        assert admin.is_admin

    async def test_member_role_with_the_transition_moves(self, client, db_session, world, queued, admin):
        role = await self._member(db_session, world, admin, ["view_issues", "edit_issues"])
        await self._transition(db_session, world, role)
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("a3", "Fixes CMD-1", email=ADMIN_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.fixed.id
        assert "CMD-1 fixes: moved" in result.detail

    async def test_member_role_without_edit_issues(self, client, db_session, world, queued, admin):
        await self._member(db_session, world, admin, ["view_issues"])
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("a4", "Fixes CMD-1", email=ADMIN_EMAIL)], queued)
        assert await _status(db_session, world.issue) == world.new.id
        assert "missing_permission:edit_issues" in result.detail

    async def test_time_needs_log_time_in_the_member_role(self, client, db_session, world, queued, admin):
        await self._member(db_session, world, admin, ["view_issues", "edit_issues"])
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("a5", "CMD-1 @2h", email=ADMIN_EMAIL)], queued)
        assert await _entries(db_session, world.issue) == []
        assert "CMD-1 time: missing_permission:log_time" in result.detail

    async def test_time_with_log_time_in_the_member_role(self, client, db_session, world, queued, admin):
        await self._member(db_session, world, admin, ["view_issues", "log_time"])
        integration = await _integration(db_session, world)
        result = await _push(client, db_session, integration, [commit("a6", "CMD-1 @2h", email=ADMIN_EMAIL)], queued)
        assert [(e.user_id, e.hours) for e in await _entries(db_session, world.issue)] == [(admin.id, Decimal("2.00"))]
        assert "CMD-1 time: logged" in result.detail

    async def test_private_issue_follows_the_member_role(self, client, db_session, world, queued, admin):
        """Admins see every private issue; through a commit only the role's issue visibility counts."""
        world.issue.is_private = True
        await db_session.commit()
        role = await self._member(db_session, world, admin, ["view_issues", "edit_issues", "log_time"])
        role.issues_visibility = "own"
        await db_session.commit()
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("a7", "Fixes CMD-1 @1h", email=ADMIN_EMAIL)], queued
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert await _entries(db_session, world.issue) == []
        assert "CMD-1 fixes: issue_not_visible" in result.detail
        assert "CMD-1 time: issue_not_visible" in result.detail

    async def test_group_membership_acts_with_the_group_role(self, client, db_session, world, queued, admin):
        role = await self._group_member(db_session, world, admin, ["view_issues", "edit_issues", "log_time"])
        await self._transition(db_session, world, role)
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("a8", "Fixes CMD-1 @2h", email=ADMIN_EMAIL)], queued
        )
        assert await _status(db_session, world.issue) == world.fixed.id
        assert [(e.user_id, e.hours) for e in await _entries(db_session, world.issue)] == [(admin.id, Decimal("2.00"))]
        assert "CMD-1 fixes: moved" in result.detail
        assert "CMD-1 time: logged" in result.detail
        await db_session.refresh(admin)
        assert admin.is_admin

    async def test_group_role_without_the_transition_is_refused(self, client, db_session, world, queued, admin):
        await self._group_member(db_session, world, admin, ["view_issues", "edit_issues"])
        await self._transition(db_session, world, world.role)  # the workflow allows it to another role only
        integration = await _integration(db_session, world)
        result = await _push(
            client, db_session, integration, [commit("a9", "Fixes CMD-1 @1h", email=ADMIN_EMAIL)], queued
        )
        assert await _status(db_session, world.issue) == world.new.id
        assert await _entries(db_session, world.issue) == []
        assert "CMD-1 fixes: transition_not_allowed" in result.detail
        assert "CMD-1 time: missing_permission:log_time" in result.detail
