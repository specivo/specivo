"""Integration tests for agent sessions.

Tests cover:
- Agent session auto-created on API key use
- User-Agent parsed for the client name and version
- List sessions via project endpoint: pagination and filters
- Session detail and its tool calls: manage_project, project scoping
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.models.project import Project
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession, **kw):
    user = UserFactory.build(**kw)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _make_admin(db: AsyncSession, **kw):
    user = AdminUserFactory.build(**kw)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _make_service_account(db: AsyncSession, **kw):
    user = ServiceAccountFactory.build(**kw)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _login(client: AsyncClient, login: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login/",
        json={"login": login, "password": TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _issue_in(db: AsyncSession, project: Project, author):
    from tests.factories.issue import IssueFactory
    from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory

    status = StatusFactory.build(name=f"{project.key} New")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"{project.key} Task", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"{project.key} Normal")
    db.add_all([tracker, priority])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
        subject=f"{project.key} otter",
    )
    db.add(issue)
    await db.flush()
    return issue


async def _make_project(db: AsyncSession, **kw) -> Project:
    proj = ProjectFactory.build(is_public=True, **kw)
    db.add(proj)
    await db.commit()
    await db.refresh(proj)
    return proj


# ---------------------------------------------------------------------------
# Tests: Agent session creation
# ---------------------------------------------------------------------------


class TestAgentSessionCreatedOnApiKeyUse:
    async def test_agent_session_created_on_api_key_use(self, client: AsyncClient, db_session: AsyncSession):
        """Making a request with an API key should create/find an agent session."""
        user = await _make_service_account(db_session, login="agent_sess_user", status="active")
        project = await _make_project(db_session, key="SESS", identifier="sess-proj")

        # Create API key
        service = ApiKeyService()
        _key, raw_key = await service.create_key(session=db_session, user_id=user.id, name="sess-key")
        await db_session.commit()

        # Make a request using the API key (any authenticated endpoint)
        resp = await client.get(
            f"/api/v1/projects/{project.key}/agent-sessions/",
            headers={
                "Authorization": f"Bearer {raw_key}",
                "User-Agent": "claude-code/1.0 (Claude opus-4)",
            },
        )
        assert resp.status_code == 200

        # The session list should contain at least one entry from our request
        # (the endpoint itself triggers session tracking)
        from sqlalchemy import select

        from specivo.models.agent_session import AgentSession

        result = await db_session.execute(select(AgentSession).where(AgentSession.api_key_id == _key.id))
        sessions = list(result.scalars().all())
        assert len(sessions) >= 1


class TestSessionClientParsed:
    async def test_session_client_parsed(self, client: AsyncClient, db_session: AsyncSession):
        """User-Agent 'claude-code/1.0 (Claude opus-4)' names the client, not a model."""
        user = await _make_service_account(db_session, login="agent_model_user", status="active")
        project = await _make_project(db_session, key="MODL", identifier="model-proj")

        service = ApiKeyService()
        _key, raw_key = await service.create_key(session=db_session, user_id=user.id, name="model-key")
        await db_session.commit()

        resp = await client.get(
            f"/api/v1/projects/{project.key}/agent-sessions/",
            headers={
                "Authorization": f"Bearer {raw_key}",
                "User-Agent": "claude-code/1.0 (Claude opus-4)",
            },
        )
        assert resp.status_code == 200

        from sqlalchemy import select

        from specivo.models.agent_session import AgentSession

        result = await db_session.execute(select(AgentSession).where(AgentSession.api_key_id == _key.id))
        session_obj = result.scalar_one_or_none()
        assert session_obj is not None
        assert session_obj.client_name == "claude-code"
        assert session_obj.client_version == "1.0"


class TestListSessions:
    async def test_a_connection_linked_to_nothing_is_not_listed(self, client: AsyncClient, db_session: AsyncSession):
        """An agent's connection gets its "connection only" session, listed only once it is linked to an issue."""
        from sqlalchemy import select

        from specivo.models.agent_work_session import AgentWorkSession

        user = await _make_service_account(db_session, login="agent_list_user", status="active")
        await _make_admin(db_session, login="admin_list_user", status="active")
        project = await _make_project(db_session, key="LIST", identifier="list-proj")
        db_session.add(Member(user_id=user.id, project_id=project.id))
        await db_session.commit()
        _key, raw_key = await ApiKeyService().create_key(session=db_session, user_id=user.id, name="list-key")
        await db_session.commit()

        await client.get(
            f"/api/v1/projects/{project.key}/agent-sessions/",
            headers={"Authorization": f"Bearer {raw_key}", "User-Agent": "claude-code/1.0"},
        )
        rows = (await db_session.execute(select(AgentWorkSession).where(AgentWorkSession.user_id == user.id))).scalars()
        assert [row.identity for row in rows] == ["connection"]

        admin_token = await _login(client, "admin_list_user")
        resp = await client.get(
            f"/api/v1/projects/{project.key}/agent-sessions/", headers={"Authorization": f"Bearer {admin_token}"}
        )
        assert resp.status_code == 200
        assert resp.json()["items"] == []


class TestExternalSessionId:
    async def test_list_filters_by_client_session_id_and_nests_the_child(
        self, client: AsyncClient, db_session: AsyncSession
    ):
        from specivo.models.agent_session import AgentSession
        from tests.integration.agent_session_world import _usage, rebuild_read_model

        user = await _make_service_account(db_session, login="agent_ext_user", status="active")
        await _make_admin(db_session, login="admin_ext_user", status="active")
        project = await _make_project(db_session, key="EXTS", identifier="exts-proj")
        db_session.add(Member(user_id=user.id, project_id=project.id))
        key, _raw = await ApiKeyService().create_key(session=db_session, user_id=user.id, name="ext-key")
        root = AgentSession(api_key_id=key.id, user_id=user.id, client_type="mcp", external_session_id="sess_root")
        child = AgentSession(
            api_key_id=key.id,
            user_id=user.id,
            client_type="mcp",
            external_session_id="sess_child",
            parent_external_session_id="sess_root",
        )
        db_session.add_all([root, child])
        await db_session.flush()
        issue = await _issue_in(db_session, project, user)
        db_session.add(_usage(user, project, issue, "0.10", external_session_id="sess_child"))
        await db_session.flush()
        built = await rebuild_read_model(db_session, user, ["sess_root", "sess_child"])
        await db_session.commit()

        token = await _login(client, "admin_ext_user")
        url = f"/api/v1/projects/{project.key}/agent-sessions/"
        for params in ({"session": "sess_child"}, {"external_session_id": "sess_child"}):
            resp = await client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
            assert resp.status_code == 200, resp.text
            [item] = resp.json()["items"]
            # The tree of the child: its parent (the root) with the child under it.
            assert item["id"] == built["sess_root"].id
            assert item["identity"] == "declared"
            # The root has no issue link of its own: a stub, it tells nothing of its own work.
            assert item["client_type"] is None and item["external_session_id"] is None
            [nested] = item["children"]
            assert nested["id"] == built["sess_child"].id
            assert nested["external_session_id"] == "sess_child"
            assert nested["parent_external_session_id"] is None
            assert nested["parent_id"] == built["sess_root"].id
            assert [i["issue_ref"] for i in nested["issues"]] == [issue.display_key]
            assert item["child_count"] == 1

        resp = await client.get(url, params={"session": "sess_unknown"}, headers={"Authorization": f"Bearer {token}"})
        assert resp.json()["items"] == []
        assert resp.json()["total_count"] == 0

    async def test_rest_requests_open_a_rest_session(self, client: AsyncClient, db_session: AsyncSession):
        from sqlalchemy import select

        from specivo.models.agent_session import AgentSession

        user = await _make_service_account(db_session, login="agent_rest_user", status="active")
        project = await _make_project(db_session, key="RSTS", identifier="rsts-proj")
        key, raw_key = await ApiKeyService().create_key(session=db_session, user_id=user.id, name="rest-key")
        await db_session.commit()

        resp = await client.get(
            f"/api/v1/projects/{project.key}/agent-sessions/", headers={"Authorization": f"Bearer {raw_key}"}
        )
        assert resp.status_code == 200

        row = (await db_session.execute(select(AgentSession).where(AgentSession.api_key_id == key.id))).scalar_one()
        assert row.client_type == "rest"


# ---------------------------------------------------------------------------
# Tests: paginated list, filters, detail and tool-call events
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    from tests.integration.agent_session_world import build_session_world

    clear_role_cache(db_session)
    yield await build_session_world(db_session, "ASR")
    clear_role_cache(db_session)


async def _bearer(client: AsyncClient, login: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {await _login(client, login)}"}


class TestListPaginationAndFilters:
    async def test_list_is_paginated_by_parents_newest_activity_first(self, client: AsyncClient, world):
        w = world
        headers = await _bearer(client, w.manager.login)
        url = f"/api/v1/projects/{w.p.key}/agent-sessions/"

        resp = await client.get(url, params={"limit": 1}, headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # Two trees: the root with the live session under it, and the connection only one.
        assert body["total_count"] == 2
        [root] = body["items"]
        assert root["id"] == w.ws_root.id
        assert root["kind"] == "main"
        assert root["issues"] == []
        assert [c["id"] for c in root["children"]] == [w.ws_live.id]
        assert root["children"][0]["issues"][0]["issue_ref"] == w.pub.display_key
        assert root["child_count"] == 1 and root["children_truncated"] is False

        resp = await client.get(url, params={"limit": 1, "offset": 1}, headers=headers)
        [hidden] = resp.json()["items"]
        assert hidden["id"] == w.ws_hidden.id
        assert hidden["identity"] == "connection"
        assert hidden["tool_call_count"] is None
        assert [i["issue_ref"] for i in hidden["issues"]] == [w.priv.display_key]

    async def test_filters_account_issue_and_active(self, client: AsyncClient, world):
        w = world
        headers = await _bearer(client, w.manager.login)
        url = f"/api/v1/projects/{w.p.key}/agent-sessions/"

        async def ids(**params) -> list[int]:
            resp = await client.get(url, params=params, headers=headers)
            assert resp.status_code == 200, resp.text
            return [i["id"] for i in resp.json()["items"]]

        assert await ids(account=w.agent.login.upper()) == [w.ws_root.id, w.ws_hidden.id]
        assert await ids(account="nobody-here") == []
        assert await ids(issue=w.pub.display_key) == [w.ws_root.id]
        assert await ids(issue=w.priv.display_key) == [w.ws_hidden.id]
        assert await ids(issue="ZZNOPE-1") == []
        assert await ids(active="true") == [w.ws_root.id]
        assert await ids(active="false") == [w.ws_hidden.id]

    async def test_member_does_not_see_the_session_on_a_hidden_issue_or_filter_by_it(self, client: AsyncClient, world):
        w = world
        headers = await _bearer(client, w.member.login)
        url = f"/api/v1/projects/{w.p.key}/agent-sessions/"

        resp = await client.get(url, headers=headers)
        assert resp.status_code == 200, resp.text
        assert [i["id"] for i in resp.json()["items"]] == [w.ws_root.id]
        assert resp.json()["total_count"] == 1
        assert w.priv.display_key not in resp.text

        resp = await client.get(url, params={"issue": w.priv.display_key}, headers=headers)
        assert resp.json()["items"] == []

    async def test_outsider_gets_404(self, client: AsyncClient, world):
        w = world
        resp = await client.get(
            f"/api/v1/projects/{w.p.key}/agent-sessions/", headers=await _bearer(client, w.outsider.login)
        )
        assert resp.status_code == 404


class TestDetailAndEvents:
    async def test_manager_reads_detail_with_counts(self, client: AsyncClient, db_session: AsyncSession, world):
        from sqlalchemy import select

        from specivo.models.security_audit import SecurityAuditLog

        w = world
        resp = await client.get(
            f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/", headers=await _bearer(client, w.manager.login)
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == w.ws_live.id
        # The steps the manager sees in this project (the live counter also counts other projects' calls).
        assert body["tool_call_count"] == 2
        assert [c["id"] for c in body["connections"]] == [w.live.id]
        assert body["connections"][0]["match"] == "declared"
        # The excluded entry still belongs to the session.
        assert body["usage_entry_count"] == 2
        assert body["parent_id"] == w.ws_root.id
        assert [i["issue_ref"] for i in body["issues"]] == [w.pub.display_key]

        viewed = (
            (
                await db_session.execute(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.resource_type == "agent_session", SecurityAuditLog.resource_id == w.ws_live.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [row.event_type for row in viewed] == ["resource_access"]
        assert viewed[0].user_id == w.manager.id
        assert viewed[0].details["agent_session_ids"] == [w.live.id]

    async def test_events_keep_project_and_projectless_rows_only(self, client: AsyncClient, world):
        w = world
        resp = await client.get(
            f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/events/",
            headers=await _bearer(client, w.manager.login),
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total_count"] == 2
        tools = [i["details"]["tool"] for i in body["items"]]
        assert tools == ["create_issue_asr", "whoami"]
        assert body["items"][0]["project_key"] == w.p.key
        assert body["items"][0]["agent_session_id"] == w.live.id
        assert body["items"][1]["project_id"] is None

    async def test_member_without_manage_project_gets_403(self, client: AsyncClient, world):
        w = world
        headers = await _bearer(client, w.member.login)
        for suffix in ("", "events/"):
            resp = await client.get(
                f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/{suffix}", headers=headers
            )
            assert resp.status_code == 403, resp.text

    async def test_session_of_another_project_or_unknown_is_404(self, client: AsyncClient, db_session, world):
        w = world
        headers = await _bearer(client, w.manager.login)
        # A window id is not a session id; the root is visible only through its child.
        for session_id in (987654321,):
            for suffix in ("", "events/"):
                resp = await client.get(
                    f"/api/v1/projects/{w.p.key}/agent-sessions/{session_id}/{suffix}", headers=headers
                )
                assert resp.status_code == 404, resp.text
        resp = await client.get(f"/api/v1/projects/{w.q.key}/agent-sessions/{w.ws_live.id}/", headers=headers)
        assert resp.status_code in (403, 404), resp.text

    async def test_admin_reads_the_hidden_issue_session(self, client: AsyncClient, world):
        w = world
        resp = await client.get(
            f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_hidden.id}/",
            headers=await _bearer(client, w.admin.login),
        )
        assert resp.status_code == 200, resp.text
        # A connection only session has no client session id, so no usage of its own.
        assert resp.json()["usage_entry_count"] == 0
        assert resp.json()["identity"] == "connection"


class TestNoCrossProjectLeaks:
    async def test_projectless_rows_of_project_tools_are_left_out(self, client: AsyncClient, world):
        w = world
        resp = await client.get(
            f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/events/",
            headers=await _bearer(client, w.manager.login),
        )
        assert resp.status_code == 200, resp.text
        assert "show_issue" not in {i["details"]["tool"] for i in resp.json()["items"]}
        assert w.q_issue.display_key not in resp.text
