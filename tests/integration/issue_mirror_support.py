"""Shared setup of the issue mirroring tests: a project, its people, and a connected GitHub repository.

Celery is not running: the hook endpoint's queueing is replaced by a recorder
and the tests run ``process_delivery`` on the test session themselves.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.repository import RepositoryDelivery, RepositoryIntegration
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.repository_hooks import ProcessResult, process_delivery
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, UserFactory
from tests.fixtures.forge_hooks import REPO, hook_path, signed_headers

MANAGER_PERMISSIONS = [
    "view_issues",
    "add_issues",
    "edit_issues",
    "manage_project",
    "manage_members",
    "set_issues_private",
]


@dataclass
class Mirror:
    project: Project
    other: Project
    tracker: Tracker
    status: IssueStatus
    priority: IssuePriority
    manager: User
    alice: User
    bob: User
    headers: dict[str, str]
    reader_role: Role
    secrets: dict[int, str] = field(default_factory=dict)


async def grant(db: AsyncSession, user: User, project: Project, role: Role) -> None:
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


async def login_headers(client: AsyncClient, login: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest_asyncio.fixture
async def mirror(client: AsyncClient, db_session: AsyncSession) -> Mirror:
    status = StatusFactory.build(name="Ghm New")
    priority = PriorityFactory.build(name="Ghm Normal", is_default=True)
    db_session.add_all([status, priority])
    await db_session.flush()
    tracker = TrackerFactory.build(name="Ghm Bug", default_status_id=status.id)
    project = ProjectFactory.build(key="GHMIR", identifier="ghmir", name="Mirror", is_public=False)
    other = ProjectFactory.build(key="GHMIS", identifier="ghmis", name="Mirror two", is_public=False)
    manager = UserFactory.build(login="ghm_manager")
    alice = UserFactory.build(login="ghm_alice", email="alice@example.com")
    bob = UserFactory.build(login="ghm_bob", email="bob@example.com")
    manager_role = Role(name="Ghm Manager", permissions=MANAGER_PERMISSIONS, issues_visibility="all")
    reader_role = Role(name="Ghm Reader", permissions=["view_issues"], issues_visibility="all")
    db_session.add_all([tracker, project, other, manager, alice, bob, manager_role, reader_role])
    await db_session.flush()
    for proj in (project, other):
        await grant(db_session, manager, proj, manager_role)
        await grant(db_session, alice, proj, reader_role)
        await grant(db_session, bob, proj, reader_role)
    await db_session.commit()
    headers = await login_headers(client, "ghm_manager")
    return Mirror(project, other, tracker, status, priority, manager, alice, bob, headers, reader_role)


@pytest.fixture
def queued(monkeypatch) -> list[int]:
    """Delivery row ids the endpoint queued for processing."""
    calls: list[int] = []

    def _record(ids):
        calls.extend(ids)
        return len(calls)

    monkeypatch.setattr("specivo.hooks.router.queue_processing", _record)
    return calls


def block(world: Mirror, **changes: Any) -> dict[str, Any]:
    """An enabled ``issue_mirror`` block on the world's tracker, telling Alice."""
    return {"enabled": True, "tracker_id": world.tracker.id, "notify_user_ids": [world.alice.id], **changes}


def repositories_path(project: Project) -> str:
    return f"/api/v1/projects/{project.key}/repositories/"


async def connect(
    client: AsyncClient,
    db: AsyncSession,
    world: Mirror,
    project: Project | None = None,
    *,
    mirror_block: dict[str, Any] | None = None,
    provider: str = "github",
    repo: str = REPO,
    expect: int = 201,
) -> RepositoryIntegration | dict:
    """Connect the repository through the API; the integration (its secret kept in ``world.secrets``)."""
    target = project or world.project
    body = {
        "provider": provider,
        "repo_full_name": repo,
        "repo_url": f"https://forge.example.com/{repo}",
        "settings": {"issue_mirror": block(world) if mirror_block is None else mirror_block},
    }
    resp = await client.post(repositories_path(target), json=body, headers=world.headers)
    assert resp.status_code == expect, resp.text
    if expect != 201:
        return resp.json()
    data = resp.json()
    integration = await db.get(RepositoryIntegration, data["id"])
    assert integration is not None
    await db.refresh(integration)
    world.secrets[integration.id] = data["secret"]
    return integration


async def post_issue(
    client: AsyncClient,
    world: Mirror,
    integration: RepositoryIntegration,
    payload: dict[str, Any],
    *,
    delivery: str | None = None,
    event: str = "issues",
):
    body = json.dumps(payload).encode()
    headers = signed_headers(
        "github", body, secret=world.secrets[integration.id], event=event, delivery=delivery or str(uuid.uuid4())
    )
    return await client.post(hook_path(integration), content=body, headers=headers)


async def deliver(
    client: AsyncClient,
    db: AsyncSession,
    world: Mirror,
    integration: RepositoryIntegration,
    payload: dict[str, Any],
    queued: list[int],
    *,
    delivery: str | None = None,
) -> ProcessResult | None:
    """Post a delivery that must be accepted, then process it: ``issue_comment`` with a comment, else ``issues``."""
    event = "issue_comment" if "comment" in payload else "issues"
    resp = await post_issue(client, world, integration, payload, delivery=delivery, event=event)
    assert resp.status_code == 202, resp.text
    # Start a fresh savepoint after the endpoint's row: a rollback in processing
    # must not take the row with it, as it cannot in production.
    await db.commit()
    # A worker task reads the integration in a session of its own.
    await db.refresh(integration)
    result = await process_delivery(db, queued[-1])
    await db.commit()
    await reload_expired(db)
    return result


async def reload_expired(db: AsyncSession) -> None:
    """Load again what a rollback in processing expired, so tests read attributes without lazy IO."""
    for obj in list(db.sync_session.identity_map.values()):
        if inspect(obj).expired:
            await db.refresh(obj)


async def settle(db: AsyncSession) -> None:
    """Process the deliveries that wait for another one, as if their time had come, until all are done."""
    for _ in range(6):
        waiting = select(RepositoryDelivery.id).where(RepositoryDelivery.status == "accepted")
        ids = list(await db.scalars(waiting.order_by(RepositoryDelivery.id)))
        if not ids:
            return
        for row_id in ids:
            row = await delivery_row(db, row_id)
            row.next_attempt_at = utcnow() - timedelta(seconds=1)
            await db.commit()
            await process_delivery(db, row_id)
            await db.commit()
            await reload_expired(db)


async def mirrored_issues(db: AsyncSession, project: Project) -> list[Issue]:
    rows = await db.execute(select(Issue).where(Issue.project_id == project.id).order_by(Issue.id))
    return list(rows.scalars().all())


async def delivery_row(db: AsyncSession, row_id: int) -> RepositoryDelivery:
    row = await db.get(RepositoryDelivery, row_id)
    assert row is not None
    await db.refresh(row)
    return row


async def git_user(db: AsyncSession) -> User:
    return (await db.execute(select(User).where(User.login == "$git"))).scalar_one()


def errors(body: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``errors`` list of an error answer."""
    return list(body.get("errors") or [])


def error_fields(body: dict[str, Any]) -> list[str]:
    """The ``field`` of each error of an error answer, in order."""
    return [str(error.get("field")) for error in errors(body)]
