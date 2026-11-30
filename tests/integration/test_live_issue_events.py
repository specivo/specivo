"""Writes over REST queue live issue events like any other writer.

The service tests in ``tests/services/test_domain_events.py`` cover the event
shapes; this module checks that the REST routes reach them and that the
event leaves only once the route has committed.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import issue_topic, project_topic
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory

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
