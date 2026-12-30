"""Resolving realtime grants with the permission service: who may subscribe to what."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import Audience, LiveEvent, project_topic
from specivo.realtime.hub import Connection, Hub, HubLimits
from specivo.realtime.topics import (
    DatabaseAuthoriser,
    Grant,
    Refusal,
    audience_allows,
    authorise,
    parse_topic,
    reauthorise,
)
from specivo.schemas.role import RoleUpdate
from specivo.services.permission_service import clear_role_cache
from specivo.services.private_note_access import NoteGrant
from specivo.services.project_service import Principal, ProjectService
from specivo.services.role_service import RoleService
from specivo.services.user_service import UserService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    """Project RTA with a reader, an "own" reader, a note reader and an outsider; issues 1 (public) and 2 (private)."""
    project = ProjectFactory.build(key="RTA", name="Realtime A", identifier="rta", is_public=False)
    other = ProjectFactory.build(key="RTB", name="Realtime B", identifier="rtb", is_public=False)
    reader = UserFactory.build(login="rt_reader")
    own_reader = UserFactory.build(login="rt_own_reader")
    note_reader = UserFactory.build(login="rt_note_reader")
    outsider = UserFactory.build(login="rt_outsider")
    admin = AdminUserFactory.build(login="rt_admin")
    status = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add_all([project, other, reader, own_reader, note_reader, outsider, admin, status])
    await db_session.flush()
    tracker = TrackerFactory.build(name="Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Normal", is_default=True, position=1)
    db_session.add_all([tracker, priority])
    await db_session.flush()

    async def member(user, permissions, visibility="default"):
        role = Role(name=f"rt-{user.login}", permissions=permissions, builtin=0, issues_visibility=visibility)
        db_session.add(role)
        await db_session.flush()
        m = Member(user_id=user.id, project_id=project.id)
        db_session.add(m)
        await db_session.flush()
        db_session.add(MemberRole(member_id=m.id, role_id=role.id))
        return m

    reader_member = await member(reader, ["view_issues"])
    await member(own_reader, ["view_issues"], "own")
    await member(note_reader, ["view_issues", "view_private_notes"])
    await member(outsider, ["view_wiki"])

    def issue(seq, author, private=False):
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=seq,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=author.id,
            is_private=private,
        )

    public_issue = issue(1, admin)
    private_issue = issue(2, admin, private=True)
    readers_private = issue(3, reader, private=True)
    db_session.add_all([public_issue, private_issue, readers_private])
    await db_session.commit()
    clear_role_cache(db_session)
    return {
        "project": project,
        "other": other,
        "reader": reader,
        "reader_member": reader_member,
        "own_reader": own_reader,
        "note_reader": note_reader,
        "outsider": outsider,
        "admin": admin,
        "public_issue": public_issue,
        "private_issue": private_issue,
        "readers_private": readers_private,
    }


async def _authorise(db_session, user, topic) -> Grant | Refusal:
    return await authorise(db_session, user.id, parse_topic(topic))


class TestProjectTopic:
    async def test_member_with_view_issues(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "project:rta")
        assert isinstance(grant, Grant)
        assert grant.topic == f"project:{world['project'].id}"
        assert grant.project_id == world["project"].id
        assert (grant.is_admin, grant.visibility, grant.note_grant) == (False, "all", NoteGrant.OWN)

    async def test_own_visibility(self, db_session, world):
        grant = await _authorise(db_session, world["own_reader"], "project:RTA")
        assert isinstance(grant, Grant)
        assert grant.visibility == "own"

    async def test_private_notes(self, db_session, world):
        grant = await _authorise(db_session, world["note_reader"], "project:RTA")
        assert isinstance(grant, Grant)
        assert grant.note_grant is NoteGrant.ALL

    async def test_admin(self, db_session, world):
        grant = await _authorise(db_session, world["admin"], "project:RTB")
        assert isinstance(grant, Grant)
        assert (grant.is_admin, grant.visibility, grant.note_grant) == (True, "all", NoteGrant.ALL)

    async def test_hidden_and_unknown_answer_the_same(self, db_session, world):
        no_view = await _authorise(db_session, world["outsider"], "project:RTA")
        not_member = await _authorise(db_session, world["reader"], "project:RTB")
        unknown = await _authorise(db_session, world["reader"], "project:NOSUCH")
        assert no_view == not_member == unknown == Refusal("not_found")

    async def test_inactive_user_is_refused(self, db_session, world):
        world["reader"].status = "deactivated"
        await db_session.commit()
        assert await _authorise(db_session, world["reader"], "project:RTA") == Refusal("not_found")


class TestIssueTopic:
    async def test_visible_issue(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "issue:RTA-1")
        assert isinstance(grant, Grant)
        assert grant.topic == f"issue:{world['public_issue'].id}"
        assert grant.project_id == world["project"].id

    async def test_private_issue_of_someone_else_is_not_found(self, db_session, world):
        assert await _authorise(db_session, world["reader"], "issue:RTA-2") == Refusal("not_found")
        assert await _authorise(db_session, world["reader"], "issue:RTA-99") == Refusal("not_found")

    async def test_own_private_issue(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "issue:RTA-3")
        assert isinstance(grant, Grant)

    async def test_own_visibility_sees_only_own_issues(self, db_session, world):
        assert await _authorise(db_session, world["own_reader"], "issue:RTA-1") == Refusal("not_found")


class TestReauthorise:
    async def test_still_allowed_gets_a_fresh_grant(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "project:RTA")
        assert isinstance(grant, Grant)
        fresh = await reauthorise(db_session, world["reader"].id, grant.expired())
        assert isinstance(fresh, Grant)
        assert fresh.topic == grant.topic
        assert fresh.resolved_at >= grant.resolved_at

    async def test_renamed_project_keeps_its_grant(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "project:RTA")
        assert isinstance(grant, Grant)
        world["project"].key = "RTZ"
        await db_session.commit()
        assert isinstance(await reauthorise(db_session, world["reader"].id, grant), Grant)

    async def test_removed_member_loses_the_grant(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "project:RTA")
        assert isinstance(grant, Grant)
        await db_session.delete(world["reader_member"])
        await db_session.commit()
        clear_role_cache(db_session)
        assert await reauthorise(db_session, world["reader"].id, grant) == Refusal("forbidden")

    async def test_issue_made_private_loses_the_grant(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "issue:RTA-1")
        assert isinstance(grant, Grant)
        world["public_issue"].is_private = True
        await db_session.commit()
        assert await reauthorise(db_session, world["reader"].id, grant) == Refusal("forbidden")

    async def test_deleted_issue_loses_the_grant(self, db_session, world):
        grant = await _authorise(db_session, world["reader"], "issue:RTA-1")
        assert isinstance(grant, Grant)
        await db_session.delete(world["public_issue"])
        await db_session.commit()
        assert await reauthorise(db_session, world["reader"].id, grant) == Refusal("forbidden")


async def _agent(db_session, world, works_for, *, member_permissions=None):
    """An administrator agent working for *works_for*; a member of RTA with *member_permissions* when given."""
    from tests.factories.user import ServiceAccountFactory

    agent = ServiceAccountFactory.build(is_admin=True, works_for_id=works_for.id, status="active")
    db_session.add(agent)
    await db_session.flush()
    if member_permissions is not None:
        role = Role(name=f"rt-{agent.login}", permissions=member_permissions, builtin=0, issues_visibility="default")
        db_session.add(role)
        await db_session.flush()
        m = Member(user_id=agent.id, project_id=world["project"].id)
        db_session.add(m)
        await db_session.flush()
        db_session.add(MemberRole(member_id=m.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)
    return agent


class TestAgentWorkingForAPerson:
    """A socket has no API key: an agent's grant follows the person it works for, as its key's reads do."""

    async def test_admin_agent_for_a_non_admin_person_gets_no_admin_grant(self, db_session, world):
        agent = await _agent(db_session, world, world["reader"], member_permissions=["view_issues"])

        grant = await _authorise(db_session, agent, "project:rta")

        assert isinstance(grant, Grant)
        assert (grant.is_admin, grant.visibility, grant.note_grant) == (False, "all", NoteGrant.PUBLIC)

    async def test_admin_agent_for_a_non_admin_person_reaches_no_other_project(self, db_session, world):
        agent = await _agent(db_session, world, world["reader"])

        assert isinstance(await _authorise(db_session, agent, "project:rtb"), Refusal)

    async def test_an_issue_the_person_cannot_see_is_not_found(self, db_session, world):
        agent = await _agent(db_session, world, world["reader"], member_permissions=["view_issues"])

        assert isinstance(await _authorise(db_session, agent, "issue:RTA-1"), Grant)
        assert isinstance(await _authorise(db_session, agent, "issue:RTA-2"), Refusal)

    async def test_admin_agent_for_an_admin_keeps_admin_grant(self, db_session, world):
        agent = await _agent(db_session, world, world["admin"])

        grant = await _authorise(db_session, agent, "project:rtb")

        assert isinstance(grant, Grant) and grant.is_admin

    async def test_a_project_grant_is_no_wider_than_the_persons(self, db_session, world):
        """The agent's own role sees every issue of RTA; its person sees only their own, or none."""
        agent = await _agent(db_session, world, world["own_reader"], member_permissions=["view_issues"])

        grant = await _authorise(db_session, agent, "project:rta")

        # The agent's own visibility, with its person's checked on top of it.
        assert isinstance(grant, Grant) and grant.visibility == "all"
        assert (grant.person_id, grant.person_visibility) == (world["own_reader"].id, "own")
        # A public issue of someone else: the agent's role shows it, its person's does not.
        others = Audience(project_id=world["project"].id, is_private=False, user_ids=[world["reader"].id])
        assert audience_allows(grant, agent.id, others) is False
        # One assigned to the person is the person's own.
        persons = Audience(project_id=world["project"].id, is_private=False, user_ids=[world["own_reader"].id])
        assert audience_allows(grant, agent.id, persons) is True

        agent.works_for_id = world["outsider"].id
        await db_session.commit()
        clear_role_cache(db_session)

        assert isinstance(await _authorise(db_session, agent, "project:rta"), Refusal)

    async def test_reauthorise_follows_the_person(self, db_session, world):
        agent = await _agent(db_session, world, world["admin"])
        grant = await _authorise(db_session, agent, "project:rtb")
        assert isinstance(grant, Grant)

        agent.works_for_id = world["reader"].id
        await db_session.commit()

        assert isinstance(await reauthorise(db_session, agent.id, grant), Refusal)


async def _open_project_subscription(hub, agent):
    messages = asyncio.Queue()
    socket = AsyncMock(spec=Connection)
    socket.send_json.side_effect = messages.put_nowait
    connection = hub.register(socket, user_id=agent.id, session_id=None)
    assert (await hub.subscribe(connection, "project:RTA")).ok
    return messages


async def _messages_before_resync(messages):
    received = []
    async with asyncio.timeout(5):
        while (message := await messages.get())["type"] != MessageType.RESYNC:
            received.append(message["type"])
    return received


@pytest.mark.parametrize("change", ["deactivate", "remove_role", "lose_view", "lose_private", "gain_private"])
async def test_open_agent_grants_follow_person_changes(db_session, world, realtime_recorder, change):
    project, person = world["project"], world["reader"]
    private = change in {"lose_private", "gain_private"}
    permissions = ["view_issues", "view_private_issues"] if private else ["view_issues"]
    agent = await _agent(db_session, world, person, member_permissions=permissions)
    other_agent = await _agent(db_session, world, world["note_reader"], member_permissions=permissions)
    person_role = Role(name="rt-person-private", permissions=permissions, builtin=0, issues_visibility="default")
    db_session.add(person_role)
    await db_session.flush()
    projects = ProjectService()
    # The other person must keep their grant even when the changed role loses a permission.
    if private:
        other_role = Role(name="rt-other-private", permissions=permissions, builtin=0, issues_visibility="default")
        db_session.add(other_role)
        await db_session.flush()
        await projects.update_member_roles(
            db_session, project, Principal.user(world["note_reader"].id), [other_role.id]
        )
    if change != "gain_private":
        await projects.update_member_roles(db_session, project, Principal.user(person.id), [person_role.id])
    await db_session.commit()
    realtime_recorder.flush()

    authoriser = DatabaseAuthoriser(lambda: nullcontext(db_session))
    hub = Hub(authoriser=authoriser, limits=HubLimits(grant_refresh_concurrency=1))
    try:
        agent_messages = await _open_project_subscription(hub, agent)
        other_messages = await _open_project_subscription(hub, other_agent)
        issue = world["private_issue"] if private else world["public_issue"]
        event = LiveEvent(
            MessageType.ISSUE_UPDATED,
            (project_topic(project.id),),
            {"issue_id": issue.id},
            Audience(project_id=project.id, is_private=private, user_ids=[issue.author_id]),
        )
        hub.dispatch(event.to_channel_message())
        hub.resync_all()
        before = [] if change == "gain_private" else [MessageType.ISSUE_UPDATED]
        assert await _messages_before_resync(agent_messages) == [MessageType.SUBSCRIBED, *before]
        assert await _messages_before_resync(other_messages) == [MessageType.SUBSCRIBED, MessageType.ISSUE_UPDATED]

        await _change_person_access(db_session, world, person_role, change)
        for control in realtime_recorder.flush():
            hub.dispatch(control.to_channel_message())
        hub.dispatch(event.to_channel_message())
        hub.resync_all()

        expected = {
            "deactivate": [MessageType.UNSUBSCRIBED],
            "remove_role": [MessageType.UNSUBSCRIBED],
            "lose_view": [MessageType.UNSUBSCRIBED],
            "lose_private": [],
            "gain_private": [MessageType.ISSUE_UPDATED],
        }
        assert await _messages_before_resync(other_messages) == [MessageType.ISSUE_UPDATED]
        assert await _messages_before_resync(agent_messages) == expected[change]
    finally:
        await hub.close()


async def _change_person_access(db_session, world, role, change):
    project, person = world["project"], world["reader"]
    principal = Principal.user(person.id)
    if change == "deactivate":
        await UserService().deactivate(db_session, person, reason="admin", actor_id=world["admin"].id)
    elif change == "remove_role":
        await ProjectService().remove_member(db_session, project, principal)
    elif change == "gain_private":
        await ProjectService().update_member_roles(db_session, project, principal, [role.id])
    else:
        permissions = ["view_issues"] if change == "lose_private" else ["view_wiki"]
        await RoleService().update(
            db_session, role.id, RoleUpdate(lock_version=role.lock_version, permissions=permissions)
        )
    await db_session.commit()


class TestIssueModuleOff:
    async def test_no_grant_without_issue_tracking_even_for_an_admin(self, db_session, world):
        from sqlalchemy import delete

        from specivo.models.project import EnabledModule

        await db_session.execute(
            delete(EnabledModule).where(
                EnabledModule.project_id == world["project"].id, EnabledModule.name == "issue_tracking"
            )
        )
        await db_session.commit()

        assert isinstance(await _authorise(db_session, world["admin"], "project:rta"), Refusal)
        assert isinstance(await _authorise(db_session, world["reader"], "issue:RTA-1"), Refusal)


# ---------------------------------------------------------------------------
# Access changes reach open subscriptions at once
# ---------------------------------------------------------------------------


def _public_event(world):
    issue = world["public_issue"]
    return LiveEvent(
        MessageType.ISSUE_UPDATED,
        (project_topic(world["project"].id),),
        {"issue_id": issue.id},
        Audience(project_id=world["project"].id, is_private=False, user_ids=[issue.author_id]),
    )


async def _after_controls(hub, realtime_recorder, world):
    """Deliver the committed control messages, then an event and a resync marker."""
    for control in realtime_recorder.flush():
        hub.dispatch(control.to_channel_message())
    hub.dispatch(_public_event(world).to_channel_message())
    hub.resync_all()


async def test_turning_issue_tracking_off_stops_events_at_once(db_session, world, realtime_recorder):
    realtime_recorder.flush()
    hub = Hub(authoriser=DatabaseAuthoriser(lambda: nullcontext(db_session)), limits=HubLimits())
    try:
        messages = await _open_project_subscription(hub, world["reader"])
        hub.dispatch(_public_event(world).to_channel_message())
        hub.resync_all()
        assert await _messages_before_resync(messages) == [MessageType.SUBSCRIBED, MessageType.ISSUE_UPDATED]

        await ProjectService().toggle_module(db_session, world["project"], "issue_tracking", False)
        await db_session.commit()
        await _after_controls(hub, realtime_recorder, world)

        assert await _messages_before_resync(messages) == [MessageType.UNSUBSCRIBED]
    finally:
        await hub.close()


async def test_sso_demotion_of_the_person_ends_the_agents_admin_grant(
    db_session, world, realtime_recorder, sso_provider
):
    """The agent's admin grant rests on its person being an administrator; it is read again at once."""
    from specivo.services.sso.claims import Known
    from specivo.services.sso.mapping import apply_mapping

    person = AdminUserFactory.build(login="rt_sso_admin")
    db_session.add(person)
    await db_session.commit()
    agent = await _agent(db_session, world, person)
    sso_provider.sync_admin_flag = True
    sso_provider.admin_groups = ["admins"]
    await db_session.commit()
    realtime_recorder.flush()

    hub = Hub(authoriser=DatabaseAuthoriser(lambda: nullcontext(db_session)), limits=HubLimits())
    try:
        messages = await _open_project_subscription(hub, agent)
        hub.resync_all()
        assert await _messages_before_resync(messages) == [MessageType.SUBSCRIBED]

        changed = await apply_mapping(
            db_session, provider=sso_provider, user=person, groups=Known(frozenset()), subject="rt-sso-subject"
        )
        await db_session.commit()
        assert changed and not person.is_admin
        await _after_controls(hub, realtime_recorder, world)

        # Not a member of RTA itself, so the agent has no grant of its own there.
        assert await _messages_before_resync(messages) == [MessageType.UNSUBSCRIBED]
    finally:
        await hub.close()


async def test_group_membership_removal_of_the_person_ends_the_agents_grant(db_session, world, realtime_recorder):
    from specivo.models.user_group import UserGroup
    from specivo.services.user_group_service import UserGroupService

    person = UserFactory.build(login="rt_group_person")
    group = UserGroup(name="rt-readers")
    role = Role(name="rt-group-role", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add_all([person, group, role])
    await db_session.flush()
    member = Member(group_id=group.id, project_id=world["project"].id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.commit()
    groups = UserGroupService()
    await groups.add_user(db_session, group.id, person.id)
    await db_session.commit()
    agent = await _agent(db_session, world, person, member_permissions=["view_issues"])
    realtime_recorder.flush()

    hub = Hub(authoriser=DatabaseAuthoriser(lambda: nullcontext(db_session)), limits=HubLimits())
    try:
        messages = await _open_project_subscription(hub, agent)
        hub.dispatch(_public_event(world).to_channel_message())
        hub.resync_all()
        assert await _messages_before_resync(messages) == [MessageType.SUBSCRIBED, MessageType.ISSUE_UPDATED]

        await groups.remove_user(db_session, group.id, person.id)
        await db_session.commit()
        await _after_controls(hub, realtime_recorder, world)

        assert await _messages_before_resync(messages) == [MessageType.UNSUBSCRIBED]
    finally:
        await hub.close()


@pytest.mark.parametrize("change", ["switch_off", "opt_out", "archive", "close"])
async def test_a_non_members_anonymous_grant_ends_with_anonymous_access(db_session, world, realtime_recorder, change):
    """A signed-in non-member reads RTA only through its anonymous role; losing it ends the grant at once."""
    from sqlalchemy import select

    from specivo.models.role import RoleBuiltin
    from specivo.schemas.project import ProjectUpdate
    from specivo.services.anonymous_access_service import (
        list_projects_with_anonymous_permissions,
        set_anonymous_access_enabled,
        set_anonymous_permissions,
    )

    project, admin, service = world["project"], world["admin"], ProjectService()
    visitor = UserFactory.build(login="rt_visitor")
    db_session.add(visitor)
    # The seeded Non member role reads issues by default; without that the
    # anonymous role is the visitor's only source of view_issues.
    non_member = (await db_session.execute(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))).scalar_one()
    non_member.permissions = [p for p in non_member.permissions if p != "view_issues"]
    await service.update(db_session, project, ProjectUpdate(is_public=True))
    await set_anonymous_permissions(db_session, project, ["view_issues"], admin)
    opted_in = [p.key for p in await list_projects_with_anonymous_permissions(db_session)]
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=opted_in)
    await db_session.commit()
    clear_role_cache(db_session)
    realtime_recorder.flush()

    hub = Hub(authoriser=DatabaseAuthoriser(lambda: nullcontext(db_session)), limits=HubLimits())
    try:
        messages = await _open_project_subscription(hub, visitor)
        hub.dispatch(_public_event(world).to_channel_message())
        hub.resync_all()
        assert await _messages_before_resync(messages) == [MessageType.SUBSCRIBED, MessageType.ISSUE_UPDATED]

        if change == "switch_off":
            await set_anonymous_access_enabled(db_session, False, admin)
        elif change == "opt_out":
            await set_anonymous_permissions(db_session, project, [], admin)
        elif change == "archive":
            await service.set_archived(db_session, project, archived=True)
        else:
            await service.update(db_session, project, ProjectUpdate(status=5))
        await db_session.commit()
        clear_role_cache(db_session)
        await _after_controls(hub, realtime_recorder, world)

        assert await _messages_before_resync(messages) == [MessageType.UNSUBSCRIBED]
    finally:
        await hub.close()
