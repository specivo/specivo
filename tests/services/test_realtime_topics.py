"""Resolving realtime grants with the permission service: who may subscribe to what."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.realtime.topics import Grant, Refusal, authorise, parse_topic, reauthorise
from specivo.services.permission_service import clear_role_cache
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
        assert (grant.is_admin, grant.visibility, grant.private_notes) == (False, "all", False)

    async def test_own_visibility(self, db_session, world):
        grant = await _authorise(db_session, world["own_reader"], "project:RTA")
        assert isinstance(grant, Grant)
        assert grant.visibility == "own"

    async def test_private_notes(self, db_session, world):
        grant = await _authorise(db_session, world["note_reader"], "project:RTA")
        assert isinstance(grant, Grant)
        assert grant.private_notes is True

    async def test_admin(self, db_session, world):
        grant = await _authorise(db_session, world["admin"], "project:RTB")
        assert isinstance(grant, Grant)
        assert (grant.is_admin, grant.visibility, grant.private_notes) == (True, "all", True)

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
