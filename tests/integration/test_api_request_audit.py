"""REST requests made with an API key or token are audited by one middleware (specivo.core.api_audit).

Writes (POST, PUT, PATCH, DELETE) write one ``api_request`` row each, refused ones too; reads
sum into one ``api_key_used`` row per key per window. Bodies, query strings and the
``Authorization`` header are never stored; browser sessions and the self-auditing ingest
endpoints write nothing here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import api_audit
from specivo.models.agent_session import AgentSession
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.security_audit_service import AuditEvent
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@dataclass
class World:
    user: User
    other: User
    project_key: str
    project_id: int
    tracker_id: int
    raw_key: str
    other_raw_key: str
    key_id: int
    issue_key: str
    lock: int = 1


async def _world(db: AsyncSession, client: AsyncClient, prefix: str = "RQA") -> World:
    user = UserFactory.build(login=f"{prefix.lower()}_member", status="active")
    other = UserFactory.build(login=f"{prefix.lower()}_outsider", status="active")
    db.add_all([user, other])
    await db.flush()
    status = StatusFactory.build(name=f"{prefix} New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{prefix} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{prefix} Normal", position=1, is_default=True)
    db.add_all([tracker, priority])
    await db.flush()
    role = Role(name=f"{prefix} Manager", permissions=["*"], builtin=0, issues_visibility="all")
    db.add(role)
    project = ProjectFactory.build(key=prefix, identifier=prefix.lower(), name=f"{prefix} project", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    service = ApiKeyService()
    key, raw = await service.create_key(session=db, user_id=user.id, name=f"{prefix}-key")
    _other_key, other_raw = await service.create_key(session=db, user_id=other.id, name=f"{prefix}-other-key")
    await db.commit()

    client.headers["Authorization"] = f"Bearer {raw}"
    created = await client.post(
        f"/api/v1/projects/{prefix}/issues/",
        json={"project_key": prefix, "subject": "Seed issue", "tracker_id": tracker.id},
    )
    assert created.status_code == 201, created.text
    # The seeding calls are not the subject of the tests.
    await api_audit.flush_open_windows()
    await db.execute(delete(SecurityAuditLog))
    await db.commit()
    api_audit._reset_for_tests()
    return World(
        user,
        other,
        prefix,
        project.id,
        tracker.id,
        raw,
        other_raw,
        key.id,
        created.json()["key"],
        created.json()["lock_version"],
    )


async def _patch(client: AsyncClient, world: World, **fields: object):
    """PATCH the world's issue with the ``lock_version`` it has now."""
    response = await client.patch(f"/api/v1/issues/{world.issue_key}/", json={"lock_version": world.lock, **fields})
    if response.status_code == 200:
        world.lock = response.json()["lock_version"]
    return response


async def _rows(db: AsyncSession, event_type: AuditEvent) -> list[SecurityAuditLog]:
    result = await db.execute(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event_type.value).order_by(SecurityAuditLog.id)
    )
    return list(result.scalars().all())


async def test_write_with_a_key_writes_one_row_with_the_route_template(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    world = await _world(db_session, client)
    response = await client.patch(
        f"/api/v1/issues/{world.issue_key}/?probe=1",
        json={"lock_version": world.lock, "subject": "Renamed"},
        headers={"User-Agent": "rq-test/1"},
    )
    assert response.status_code == 200, response.text

    rows = await _rows(db_session, AuditEvent.API_REQUEST)
    assert len(rows) == 1
    row = rows[0]
    assert row.user_id == world.user.id
    assert row.user_agent == "rq-test/1"
    assert row.ip_address
    assert row.request_id == response.headers["x-request-id"]
    assert row.details["route"] == "/api/v1/issues/{issue_ref}/"
    assert row.details["method"] == "PATCH"
    assert row.details["status"] == 200
    assert row.details["auth"] == "api_key"
    assert row.details["api_key_id"] == world.key_id
    assert row.details["api_key_name"] == "RQA-key"
    assert row.details["params"] == {"issue_ref": world.issue_key}
    assert row.details["source"] == "rest"
    # The project the route names is on the row, so a project's session timeline shows it.
    assert row.project_id == world.project_id


async def test_the_row_names_the_agent_session_and_counts_it(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await _world(db_session, client)
    response = await _patch(client, world, subject="Counted")
    assert response.status_code == 200
    row = (await _rows(db_session, AuditEvent.API_REQUEST))[0]
    assert row.agent_session_id is not None
    session = await db_session.get(AgentSession, row.agent_session_id)
    assert session is not None
    await db_session.refresh(session)
    # The seeding write of the world counted too.
    assert session.tool_call_count == 2


async def test_a_refused_write_is_logged_with_its_status(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await _world(db_session, client)
    missing = await client.patch(f"/api/v1/issues/{world.project_key}-9999/", json={"lock_version": 1, "subject": "x"})
    assert missing.status_code == 404
    invalid = await _patch(client, world, tracker_id="not-a-number")
    assert invalid.status_code == 422
    client.headers["Authorization"] = f"Bearer {world.other_raw_key}"
    forbidden = await _patch(client, world, subject="x")
    assert forbidden.status_code in (403, 404)

    rows = await _rows(db_session, AuditEvent.API_REQUEST)
    assert [r.details["status"] for r in rows] == [404, 422, forbidden.status_code]
    assert rows[2].user_id == world.other.id


async def test_no_body_query_or_secret_is_stored(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await _world(db_session, client)
    body_marker = "BODYMARKER-7f3a"
    query_marker = "QUERYMARKER-91bc"
    response = await client.patch(
        f"/api/v1/issues/{world.issue_key}/?secret={query_marker}",
        json={"lock_version": world.lock, "subject": body_marker, "description": body_marker},
    )
    assert response.status_code == 200
    await client.get(f"/api/v1/issues/{world.issue_key}/?q={query_marker}")
    await api_audit.flush_open_windows()

    rows = (await db_session.execute(select(SecurityAuditLog))).scalars().all()
    assert rows
    dump = json.dumps(
        [
            {
                "details": r.details,
                "user_agent": r.user_agent,
                "ip": r.ip_address,
                "request_id": r.request_id,
                "event": r.event_type,
            }
            for r in rows
        ]
    )
    for secret in (body_marker, query_marker, world.raw_key, "Bearer", "Authorization"):
        assert secret not in dump


async def test_reads_make_one_row_per_key_and_window_with_a_count(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    world = await _world(db_session, client)
    for _ in range(3):
        assert (await client.get(f"/api/v1/issues/{world.issue_key}/")).status_code == 200
    assert (await client.get(f"/api/v1/issues/{world.project_key}-9999/")).status_code == 404
    assert (await client.get("/api/v1/projects/")).status_code == 200

    # Nothing per read; the window row follows when the window ends.
    assert await _rows(db_session, AuditEvent.API_KEY_USED) == []
    await api_audit.flush_open_windows()
    rows = await _rows(db_session, AuditEvent.API_KEY_USED)
    assert len(rows) == 1
    details = rows[0].details
    assert rows[0].user_id == world.user.id
    assert details["reads"] == 5
    assert details["refused"] == 1
    assert details["routes"] == {"/api/v1/issues/{issue_ref}/": 4, "/api/v1/projects/": 1}
    assert details["api_key_id"] == world.key_id
    assert details["window_seconds"] == api_audit.READ_WINDOW_SECONDS
    assert await _rows(db_session, AuditEvent.API_REQUEST) == []

    # A new window starts with the next read.
    await client.get("/api/v1/projects/")
    await api_audit.flush_open_windows()
    assert len(await _rows(db_session, AuditEvent.API_KEY_USED)) == 2


async def test_read_windows_work_without_redis(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world(db_session, client)

    async def no_redis() -> None:
        return None

    monkeypatch.setattr(api_audit, "_redis", no_redis)
    for _ in range(4):
        await client.get("/api/v1/projects/")
    await api_audit.flush_open_windows()
    rows = await _rows(db_session, AuditEvent.API_KEY_USED)
    assert len(rows) == 1
    assert rows[0].details["reads"] == 4
    assert rows[0].user_id == world.user.id
    # Writes still log, and no guard is needed to do so.
    assert (await _patch(client, world, subject="No Redis")).status_code == 200
    assert len(await _rows(db_session, AuditEvent.API_REQUEST)) == 1


async def test_ingest_endpoints_are_not_audited_twice(client: AsyncClient, db_session: AsyncSession) -> None:
    await _world(db_session, client)
    for url in ("/api/v1/ai-usage/ingest/", "/api/v1/agent-activity/ingest/"):
        response = await client.post(url, content=b"{}", headers={"Content-Type": "application/json"})
        assert response.status_code in (200, 400, 422), response.text
    assert await _rows(db_session, AuditEvent.API_REQUEST) == []


async def test_a_browser_session_is_not_logged(
    auth_client: AsyncClient, db_session: AsyncSession, client: AsyncClient
) -> None:
    token = auth_client.state.token  # type: ignore[attr-defined]
    client.headers.pop("Authorization", None)
    client.cookies.set("access_token", token)
    assert (await client.get("/api/v1/projects/")).status_code == 200
    await client.patch("/api/v1/users/me/preferences/activity-per-page/?per_page=25")
    await api_audit.flush_open_windows()
    rows = (
        (
            await db_session.execute(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.event_type.in_([AuditEvent.API_REQUEST.value, AuditEvent.API_KEY_USED.value])
                )
            )
        )
        .scalars()
        .all()
    )
    # The bearer-token calls of the fixture's own sign-in are not part of this client's session.
    assert [r for r in rows if r.details.get("auth") == "cookie"] == []
    assert rows == []


async def test_a_bearer_token_is_audited_as_a_token(auth_client: AsyncClient, db_session: AsyncSession) -> None:
    response = await auth_client.patch("/api/v1/users/me/preferences/activity-per-page/?per_page=25")
    assert response.status_code in (200, 422), response.text
    rows = await _rows(db_session, AuditEvent.API_REQUEST)
    assert len(rows) == 1
    assert rows[0].details["auth"] == "token"
    assert "api_key_id" not in rows[0].details
    assert rows[0].user_id == auth_client.state.user.id  # type: ignore[attr-defined]


async def test_a_failing_audit_write_never_fails_the_request(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world(db_session, client)

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(api_audit, "_write_rows", broken)
    response = await _patch(client, world, subject="Still saved")
    assert response.status_code == 200
    assert response.json()["subject"] == "Still saved"
    assert await _rows(db_session, AuditEvent.API_REQUEST) == []


async def test_a_write_flood_is_capped_with_one_marked_row(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await _world(db_session, client)
    # The world's seeding write took the first place of the minute.
    monkeypatch.setattr(api_audit, "WRITE_ROWS_PER_MINUTE", 3)
    for index in range(4):
        await _patch(client, world, subject=f"Flood {index}")
    rows = await _rows(db_session, AuditEvent.API_REQUEST)
    assert len(rows) == 2
    assert "rate_capped" not in rows[0].details
    assert rows[1].details["rate_capped"] == 3


async def test_a_new_event_type_is_in_the_viewer_category(
    admin_client: AsyncClient, db_session: AsyncSession, client: AsyncClient
) -> None:
    world = await _world(db_session, client)
    await _patch(client, world, subject="Listed")
    listed = await admin_client.get("/api/v1/admin/audit-logs/", params={"event_type": "api_request"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["total_count"] >= 1
