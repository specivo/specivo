"""The 0.15.0 notification routes and pages still answer on the new model.

Covers:
- ``GET /api/v1/notifications/`` returns rendered items with a cursor and the
  unread count; an item for an issue the reader cannot see has no subject
- ``GET /api/v1/notifications/unread-count/``, ``PATCH .../{id}/read/`` (404
  for another user's row), ``POST .../mark-all-read/``
- the notifications page and the dashboard render the rows, and the page
  pages by cursor
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def setup(db_session: AsyncSession) -> tuple[Project, User, list[Issue]]:
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    project = ProjectFactory.build(key="NKA", identifier="nka", name="Kept Alive", is_public=False)
    actor = UserFactory.build(login="nka_actor", display_name="Maya Chen")
    db_session.add_all([tracker, status, priority, project, actor])
    await db_session.flush()
    issues = [
        IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=actor.id,
            subject=f"Kept alive {n}",
        )
        for n in range(1, 4)
    ]
    db_session.add_all(issues)
    await db_session.commit()
    return project, actor, issues


async def _rows(db: AsyncSession, user_id: int, project: Project, actor: User, issues: list[Issue]) -> list[int]:
    now = utcnow()
    rows = [
        NotificationFactory.build(
            user_id=user_id,
            kind=kind,
            project_id=project.id,
            issue_id=issue.id,
            actor_id=actor.id,
            last_event_at=now - timedelta(minutes=n),
        )
        for n, (kind, issue) in enumerate(zip(["comment", "assignment", "status_change"], issues, strict=True))
    ]
    db.add_all(rows)
    await db.commit()
    return [r.id for r in rows]


async def test_list_count_read_and_mark_all_read(admin_client: AsyncClient, db_session: AsyncSession, setup) -> None:
    project, actor, issues = setup
    ids = await _rows(db_session, admin_client.state.user.id, project, actor, issues)

    resp = await admin_client.get("/api/v1/notifications/", params={"limit": 2})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [i["id"] for i in body["items"]] == ids[:2]
    assert body["unread_count"] == 3 and body["next_cursor"]
    first = body["items"][0]
    assert first["title"] == "Maya Chen commented"
    assert first["subject"] == {"type": "issue", "ref": "NKA-1", "title": "Kept alive 1", "url": "/issue/NKA-1/"}
    assert first["project"] == {"key": "NKA", "name": "Kept Alive"}
    assert first["accessible"] is True and first["read_at"] is None

    rest = (await admin_client.get("/api/v1/notifications/", params={"cursor": body["next_cursor"]})).json()
    assert [i["id"] for i in rest["items"]] == ids[2:] and rest["next_cursor"] is None
    assert (await admin_client.get("/api/v1/notifications/", params={"cursor": "garbage"})).status_code == 422

    assert (await admin_client.get("/api/v1/notifications/unread-count/")).json() == {"count": 3}
    read = await admin_client.patch(f"/api/v1/notifications/{ids[0]}/read/")
    assert read.status_code == 200, read.text
    assert read.json()["read_at"] is not None
    assert (await admin_client.get("/api/v1/notifications/unread-count/")).json() == {"count": 2}
    unread_only = (await admin_client.get("/api/v1/notifications/", params={"unread_only": "true"})).json()
    assert [i["id"] for i in unread_only["items"]] == ids[1:]

    marked = await admin_client.post("/api/v1/notifications/mark-all-read/")
    assert marked.status_code == 200 and marked.json() == {"marked": 2}
    assert (await admin_client.get("/api/v1/notifications/unread-count/")).json() == {"count": 0}


async def test_another_users_notification_is_404(
    admin_client: AsyncClient, auth_client: AsyncClient, db_session: AsyncSession, setup
) -> None:
    project, actor, issues = setup
    ids = await _rows(db_session, admin_client.state.user.id, project, actor, issues)
    assert (await auth_client.patch(f"/api/v1/notifications/{ids[0]}/read/")).status_code == 404
    assert (await auth_client.get("/api/v1/notifications/")).json()["items"] == []


async def test_an_item_for_an_issue_the_reader_cannot_see_has_no_subject(
    auth_client: AsyncClient, db_session: AsyncSession, setup
) -> None:
    project, actor, issues = setup
    await _rows(db_session, auth_client.state.user.id, project, actor, issues)
    items = (await auth_client.get("/api/v1/notifications/")).json()["items"]
    assert len(items) == 3
    for item in items:
        assert item["accessible"] is False
        assert item["title"] == "An item you can no longer access"
        assert item["subject"] is None and item["project"] is None and item["excerpt"] is None
        assert item["actors"] == [] and item["changes"] == []
    assert "Kept alive" not in str(items) and "Maya Chen" not in str(items)


async def test_the_pages_render_the_rows(admin_client: AsyncClient, db_session: AsyncSession, setup) -> None:
    project, actor, issues = setup
    await _rows(db_session, admin_client.state.user.id, project, actor, issues)

    page = await admin_client.get("/my/notifications/", params={"limit": 2})
    assert page.status_code == 200, page.text
    assert "Maya Chen commented" in page.text and "Kept alive 1" in page.text
    assert "cursor=" in page.text  # a link to the next page
    assert "Maya Chen changed the status" not in page.text  # third row is on the next page
    assert "All (" not in page.text  # the tab carries no count it does not have

    dashboard = await admin_client.get("/")
    assert dashboard.status_code == 200, dashboard.text
    assert "Maya Chen assigned this to you" in dashboard.text
