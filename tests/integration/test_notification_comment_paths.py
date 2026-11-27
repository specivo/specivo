"""Every way of commenting or describing notifies the same people, once each.

A private project whose members hold ``view_issues`` and ``add_issue_notes``
(visibility ``all``). One issue written by ``author``, assigned to
``assignee`` and watched by ``watcher`` (and, automatically, nobody else: the
issue is made by the factory). ``mentioned`` is a member who does not watch;
``outsider`` is not a member. ``commenter`` writes.

The MCP path is in ``test_mcp_comment_notifications`` (serial) and the
repository hook path in ``test_repository_hooks``.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.watcher import Watcher
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

KEY = "NCP"
NAMES = ("commenter", "author", "assignee", "watcher", "mentioned", "outsider")


@dataclass
class World:
    project: Project
    users: dict[str, User]
    issue: Issue
    tracker_id: int

    def name_of(self, user_id: int) -> str:
        return next(n for n, u in self.users.items() if u.id == user_id)


@pytest_asyncio.fixture
async def ncp(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="NCP Open")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="NCP Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="NCP Normal", is_default=True)
    project = ProjectFactory.build(key=KEY, identifier="ncp", is_public=False)
    role = Role(
        name="NCP Developer",
        permissions=["view_issues", "add_issues", "edit_issues", "add_issue_notes"],
        builtin=0,
        issues_visibility="all",
    )
    db.add_all([tracker, priority, project, role])
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    users = {n: UserFactory.build(login=f"ncp_{n}", status="active", email=f"ncp_{n}@example.com") for n in NAMES}
    db.add_all(users.values())
    await db.flush()
    for name, user in users.items():
        if name == "outsider":
            continue
        member = Member(project_id=project.id, user_id=user.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    issue: Issue = IssueFactory.build(
        project_id=project.id,
        project_key=KEY,
        subject="NCP subject",
        author_id=users["author"].id,
        assigned_to_id=users["assignee"].id,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
    )
    db.add(issue)
    await db.flush()
    db.add(Watcher(issue_id=issue.id, user_id=users["watcher"].id))
    await db.commit()
    clear_role_cache(db)
    return World(project, users, issue, tracker.id)


async def rows_by_name(db: AsyncSession, world: World, issue_id: int | None = None) -> dict[str, tuple[str, int]]:
    """``{name: (kind, event_count)}`` of the rows about the issue; fails on two rows for one user."""
    result = await db.execute(
        select(Notification.user_id, Notification.kind, Notification.event_count).where(
            Notification.issue_id == (issue_id or world.issue.id)
        )
    )
    out: dict[str, tuple[str, int]] = {}
    for user_id, kind, count in result.all():
        name = world.name_of(user_id)
        assert name not in out, f"{name} got two rows"
        out[name] = (kind, count)
    return out


EXPECTED_FOR_A_COMMENT = {
    "assignee": ("comment", 1),
    "watcher": ("comment", 1),
    "mentioned": ("mention", 1),
}


async def _headers(client: AsyncClient, user: User) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def test_a_rest_comment_notifies_watchers_the_assignee_and_mentioned_users_once(
    client: AsyncClient, db_session: AsyncSession, ncp: World
) -> None:
    resp = await client.post(
        f"/api/v1/issues/{ncp.issue.display_key}/journals/",
        json={"notes": "NCP over to @ncp_mentioned, cc @ncp_watcher @ncp_outsider @ncp_commenter"},
        headers=await _headers(client, ncp.users["commenter"]),
    )
    assert resp.status_code == 201, resp.text

    expected = {**EXPECTED_FOR_A_COMMENT, "watcher": ("mention", 1)}
    assert await rows_by_name(db_session, ncp) == expected


async def test_a_rest_issue_with_mentions_in_its_description_notifies_them(
    client: AsyncClient, db_session: AsyncSession, ncp: World
) -> None:
    resp = await client.post(
        f"/api/v1/projects/{KEY}/issues/",
        json={
            "project_key": KEY,
            "tracker_id": ncp.tracker_id,
            "subject": "NCP new",
            "description": "NCP for @ncp_mentioned and @ncp_outsider",
            "assigned_to_id": ncp.users["assignee"].id,
        },
        headers=await _headers(client, ncp.users["commenter"]),
    )
    assert resp.status_code == 201, resp.text
    issue_id = resp.json()["id"]

    assert await rows_by_name(db_session, ncp, issue_id) == {
        "mentioned": ("mention", 1),
        "assignee": ("assignment", 1),
    }


async def test_a_description_edit_notifies_only_the_newly_mentioned(
    client: AsyncClient, db_session: AsyncSession, ncp: World
) -> None:
    headers = await _headers(client, ncp.users["commenter"])
    ref = ncp.issue.display_key
    first = await client.patch(
        f"/api/v1/issues/{ref}/",
        json={"description": "NCP ask @ncp_watcher", "lock_version": ncp.issue.lock_version},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    second = await client.patch(
        f"/api/v1/issues/{ref}/",
        json={"description": "NCP ask @ncp_watcher and @ncp_mentioned", "lock_version": first.json()["lock_version"]},
        headers=headers,
    )
    assert second.status_code == 200, second.text

    mentioned = await db_session.execute(
        select(Notification.kind).where(Notification.user_id == ncp.users["mentioned"].id)
    )
    assert mentioned.scalars().all() == ["mention"]
    # The watcher was mentioned once (first edit); the second edit is a field change for them.
    result = await db_session.execute(
        select(Notification.kind, Notification.event_count).where(
            Notification.user_id == ncp.users["watcher"].id, Notification.issue_id == ncp.issue.id
        )
    )
    assert sorted(result.all()) == [("issue_change", 1), ("mention", 1)]


async def test_a_rest_status_change_with_other_fields_is_one_status_change_row(
    client: AsyncClient, db_session: AsyncSession, ncp: World
) -> None:
    other = StatusFactory.build(name="NCP Doing")
    db_session.add(other)
    await db_session.commit()

    resp = await client.patch(
        f"/api/v1/issues/{ncp.issue.display_key}/",
        json={"status_id": other.id, "subject": "NCP renamed", "lock_version": ncp.issue.lock_version},
        headers=await _headers(client, ncp.users["commenter"]),
    )
    assert resp.status_code == 200, resp.text

    rows = await db_session.execute(
        select(Notification).where(
            Notification.user_id == ncp.users["watcher"].id, Notification.issue_id == ncp.issue.id
        )
    )
    [row] = rows.scalars().all()
    assert row.kind == "status_change"
    assert {c["field"] for c in row.data["events"][0]["changes"]} == {"subject", "status_id"}
