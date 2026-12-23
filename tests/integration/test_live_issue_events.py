"""Writes over REST and MCP queue live issue events like any other writer.

The service tests in ``tests/services/test_domain_events.py`` cover the event
shapes; this module checks that the REST routes and the MCP tools reach them,
that the event leaves only once the write has committed, and that an edit of
the title or the description is a field change both live and in the check
after a reconnect.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.mcp import tools
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import issue_topic, project_topic
from specivo.schemas.issue import IssueCreate
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, admin_client) -> dict:
    db = db_session
    new = StatusFactory.build(name="LIE New", position=1, category="backlog")
    doing = StatusFactory.build(name="LIE Doing", position=2, category="active")
    db.add_all([new, doing])
    await db.flush()
    tracker = TrackerFactory.build(name="LIE Task", default_status_id=new.id)
    priority = PriorityFactory.build(name="LIE Normal", position=1, is_default=True)
    project = ProjectFactory.build(key="LIE", identifier="lie", name="Live issue events")
    db.add_all([tracker, priority, project])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    issue = await IssueService().create(
        db, project, IssueCreate(project_key="LIE", tracker_id=tracker.id, subject="Live"), admin_client.state.user
    )
    await db.commit()
    return {"project": project, "issue": issue, "new": new, "doing": doing}


async def test_status_change_over_rest(admin_client, db_session, world, realtime_recorder) -> None:
    issue: Issue = world["issue"]
    realtime_recorder.flush()

    resp = await admin_client.patch(
        f"/api/v1/issues/{issue.display_key}/",
        json={"status_id": world["doing"].id, "lock_version": issue.lock_version},
    )
    assert resp.status_code == 200, resp.text

    events = [e for e in realtime_recorder.flush() if e.type == MessageType.ISSUE_UPDATED]
    assert len(events) == 1
    (event,) = events
    assert event.topics == (project_topic(world["project"].id), issue_topic(issue.id))
    assert "status_id" in event.payload["changed"]
    assert event.payload["status"] == {"from": world["new"].id, "to": world["doing"].id}
    assert event.audience is not None and event.audience.project_id == world["project"].id


async def test_comment_over_rest(admin_client, db_session, world, realtime_recorder) -> None:
    issue: Issue = world["issue"]
    realtime_recorder.flush()

    resp = await admin_client.post(f"/api/v1/issues/{issue.display_key}/journals/", json={"notes": "Looks good"})
    assert resp.status_code == 201, resp.text

    events = realtime_recorder.flush()
    assert [e.type for e in events] == [MessageType.ISSUE_COMMENTED]
    assert events[0].topics == (issue_topic(issue.id),)
    assert events[0].payload["journal_id"] == resp.json()["id"]


# -- edits of the title and the description ---------------------------------
#
# The issue page tells a field change from new activity by ``changed``: every
# path that edits the subject or the description must name them there, and
# the check after a reconnect must report the same edit as a field change.


async def _reader(db: AsyncSession, project_id: int) -> User:
    """A member who may read the issue: the person with the page open."""
    reader = UserFactory.build(login="lie_reader", status="active")
    db.add(reader)
    await db.flush()
    role = Role(name="LIE reader", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    member = Member(user_id=reader.id, project_id=project_id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    return reader


def _updates(recorder) -> list:  # type: ignore[no-untyped-def]
    return [e for e in recorder.flush() if e.type == MessageType.ISSUE_UPDATED]


async def test_a_subject_and_description_edit_over_rest_names_both(
    admin_client, db_session, world, realtime_recorder
) -> None:
    issue: Issue = world["issue"]
    realtime_recorder.flush()

    resp = await admin_client.patch(
        f"/api/v1/issues/{issue.display_key}/",
        json={"subject": "Renamed over REST", "description": "New text", "lock_version": issue.lock_version},
    )
    assert resp.status_code == 200, resp.text

    (event,) = _updates(realtime_recorder)
    assert sorted(event.payload["changed"]) == ["description", "subject"]
    assert event.payload["actor_id"] == admin_client.state.user.id


async def test_a_subject_and_description_edit_over_mcp_names_both(
    admin_client, db_session, world, realtime_recorder
) -> None:
    issue: Issue = world["issue"]
    realtime_recorder.flush()

    await tools._update_issue(
        db_session, admin_client.state.user, issue.display_key, subject="Renamed by an agent", description="Agent text"
    )
    await db_session.commit()

    (event,) = _updates(realtime_recorder)
    assert sorted(event.payload["changed"]) == ["description", "subject"]
    assert event.topics == (project_topic(world["project"].id), issue_topic(issue.id))


async def test_an_mcp_description_edit_names_the_description(
    admin_client, db_session, world, realtime_recorder
) -> None:
    issue: Issue = world["issue"]
    await tools._update_issue(db_session, admin_client.state.user, issue.display_key, description="Draft one")
    await db_session.commit()
    realtime_recorder.flush()

    await tools._edit_description(
        db_session, admin_client.state.user, issue.display_key, search_text="one", replace_text="two"
    )
    await db_session.commit()

    (event,) = _updates(realtime_recorder)
    assert event.payload["changed"] == ["description"]
    assert event.topics == (project_topic(world["project"].id), issue_topic(issue.id))


async def test_the_check_after_a_reconnect_reports_a_text_edit_as_a_field_change(
    admin_client, client, db_session, world, realtime_recorder
) -> None:
    """The page was rendered, an agent rewrote the text, the page reconnects and asks what changed."""
    issue: Issue = world["issue"]
    reader = await _reader(db_session, world["project"].id)
    rendered_lock = issue.lock_version
    rendered_journal = await db_session.scalar(select(func.max(Journal.id)).where(Journal.issue_id == issue.id))

    await tools._update_issue(
        db_session, admin_client.state.user, issue.display_key, subject="Renamed while away", description="New"
    )
    await db_session.commit()
    edit = await db_session.scalar(select(func.max(Journal.id)).where(Journal.issue_id == issue.id))
    assert edit is not None and edit != rendered_journal

    token = _make_access_token(reader, get_settings())
    resp = await client.get(
        f"/api/v1/issues/{issue.display_key}/live-state/",
        params={"since": rendered_journal or 0, "fields_since": rendered_journal or 0, "lock_version": rendered_lock},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    state = resp.json()
    assert state["fields_changed"] is True
    assert state["new_journal_ids"] == [edit]
    assert state["lock_version"] != rendered_lock
