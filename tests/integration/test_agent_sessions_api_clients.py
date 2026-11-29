"""API client windows: REST key use with no agent identity (``client_kind = 'api'``).

A call with an API key from curl, ``python-httpx``, CI or a script opens a window of kind
``api``; the same with ``X-Agent-Session-Id`` (or from a known AI tool) is an agent window.
``api`` windows are left out of the project's agent session list, the issue Agents tab and
the dashboard; ``kind=api`` lists them for callers with ``manage_project`` (empty for
anyone else), as the project's when they have an audit row there.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services import dashboard_service
from specivo.services.agent_session_service import CLIENT_KIND_AGENT, CLIENT_KIND_API
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CURL = {"User-Agent": "curl/8.5.0"}


@dataclass
class World:
    p: Project
    q: Project
    tracker_id: int
    bot: User
    manager: User
    member: User
    q_manager: User
    bot_key: str
    bot_key_id: int
    manager_q_key: str


async def _role(db: AsyncSession, name: str, permissions: list[str]) -> Role:
    role = Role(name=name, permissions=permissions, builtin=0, issues_visibility="all")
    db.add(role)
    await db.flush()
    return role


async def _member(db: AsyncSession, project: Project, user: User, role: Role) -> None:
    member = Member(project_id=project.id, user_id=user.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    status = StatusFactory.build(name="Apc New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="Apc Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Apc Normal", position=1, is_default=True)
    p = ProjectFactory.build(key="APCP", identifier="apcp", name="Apc P", is_public=False)
    q = ProjectFactory.build(key="APCQ", identifier="apcq", name="Apc Q", is_public=False)
    db.add_all([tracker, priority, p, q])
    await db.flush()
    for project in (p, q):
        db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    bot = ServiceAccountFactory.build(login="apc_bot", status="active")
    manager = UserFactory.build(login="apc_manager", status="active")
    member = UserFactory.build(login="apc_member", status="active")
    q_manager = UserFactory.build(login="apc_qmanager", status="active")
    db.add_all([bot, manager, member, q_manager])
    await db.flush()
    managers = await _role(db, "Apc Manager", ["*"])
    viewers = await _role(db, "Apc Viewer", ["view_issues"])
    await _member(db, p, bot, managers)
    await _member(db, q, bot, managers)
    await _member(db, p, manager, managers)
    await _member(db, q, manager, managers)
    await _member(db, p, member, viewers)
    await _member(db, q, q_manager, managers)
    keys = ApiKeyService()
    bot_key, bot_raw = await keys.create_key(db, user_id=bot.id, name="apc-ci-key")
    _limited, limited_raw = await keys.create_key(
        db, user_id=manager.id, name="apc-q-only", scopes={"projects": [q.key]}
    )
    await db.commit()
    clear_role_cache(db)
    yield World(p, q, tracker.id, bot, manager, member, q_manager, bot_raw, bot_key.id, limited_raw)
    clear_role_cache(db)


async def _jwt(client: AsyncClient, user: User) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_issue(client: AsyncClient, w: World, project: Project, headers: dict[str, str]) -> dict:
    resp = await client.post(
        f"/api/v1/projects/{project.key}/issues/",
        json={"project_key": project.key, "subject": "Apc issue", "tracker_id": w.tracker_id},
        headers={"Authorization": f"Bearer {w.bot_key}", **headers},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _windows(db: AsyncSession, w: World) -> list[AgentSession]:
    stmt = (
        select(AgentSession)
        .where(AgentSession.api_key_id == w.bot_key_id)
        .order_by(AgentSession.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _api_and_agent_windows(client: AsyncClient, db: AsyncSession, w: World) -> tuple[AgentSession, AgentSession]:
    """A curl window with a write in P, and an agent window (``X-Agent-Session-Id``) with a write in P.

    The agent's client session reported usage on the issue it created, so its session is linked there.
    """
    await _create_issue(client, w, w.p, CURL)
    created = await _create_issue(client, w, w.p, {**CURL, "X-Agent-Session-Id": "apc-run-1"})
    api, agent = await _windows(db, w)
    await _link(db, w, created["id"], "apc-run-1")
    return api, agent


async def _link(db: AsyncSession, w: World, issue_id: int, client_session: str) -> int:
    """Usage of *client_session* on the issue, and the read model rebuilt: returns the session's id."""
    from tests.integration.agent_session_world import _usage, rebuild_read_model

    issue = await db.get(Issue, issue_id)
    assert issue is not None
    db.add(_usage(w.bot, w.p, issue, "0.10", external_session_id=client_session))
    await db.flush()
    built = await rebuild_read_model(db, w.bot, [client_session])
    await db.commit()
    return built[client_session].id


# ---------------------------------------------------------------------------
# Classification of a new window
# ---------------------------------------------------------------------------


async def test_curl_and_httpx_are_api_clients_and_a_client_session_id_makes_an_agent(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    api, agent = await _api_and_agent_windows(client, db_session, w)
    assert (api.client_type, api.client_name, api.client_kind) == ("rest", "curl", CLIENT_KIND_API)
    assert (agent.external_session_id, agent.client_kind) == ("apc-run-1", CLIENT_KIND_AGENT)

    # python-httpx joins the key's plain REST window; it stays an API client.
    resp = await client.get(
        f"/api/v1/projects/{w.p.key}/",
        headers={"Authorization": f"Bearer {w.bot_key}", "User-Agent": "python-httpx/0.28"},
    )
    assert resp.status_code == 200
    assert [s.client_kind for s in await _windows(db_session, w)] == [CLIENT_KIND_API, CLIENT_KIND_AGENT]


async def test_an_ai_tool_calling_rest_is_an_agent(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    await _create_issue(client, w, w.p, {"User-Agent": "claude-code/2.1.0 (external, cli)"})
    [window] = await _windows(db_session, w)
    assert window.client_kind == CLIENT_KIND_AGENT


# ---------------------------------------------------------------------------
# The project's list: agents by default, API clients with kind=api for managers
# ---------------------------------------------------------------------------


async def test_default_list_has_no_api_client_window(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    await _api_and_agent_windows(client, db_session, w)
    resp = await client.get(f"/api/v1/projects/{w.p.key}/agent-sessions/", headers=await _jwt(client, w.manager))
    assert resp.status_code == 200, resp.text
    [item] = resp.json()["items"]
    assert item["external_session_id"] == "apc-run-1"
    assert (item["kind"], item["client_kind"]) == ("main", "agent")
    assert "apc-ci-key" not in resp.text


async def test_kind_api_lists_the_windows_for_a_manager(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    api, _agent = await _api_and_agent_windows(client, db_session, w)
    resp = await client.get(
        f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api", headers=await _jwt(client, w.manager)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_count"] == 1
    [item] = body["items"]
    assert item["id"] == api.id
    assert item["client_kind"] == "api"
    assert (item["account_login"], item["api_key_name"], item["client_name"]) == ("apc_bot", "apc-ci-key", "curl")
    assert item["tool_call_count"] >= 1
    assert item["started_at"] and item["last_activity_at"]

    # Filters: the account and the active state apply; an issue matches no API client window.
    jwt = await _jwt(client, w.manager)
    base = f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api"
    assert (await client.get(f"{base}&account=apc_bot", headers=jwt)).json()["total_count"] == 1
    assert (await client.get(f"{base}&account=apc_member", headers=jwt)).json()["total_count"] == 0
    assert (await client.get(f"{base}&active=true", headers=jwt)).json()["total_count"] == 1
    assert (await client.get(f"{base}&active=false", headers=jwt)).json()["total_count"] == 0


async def test_kind_api_is_empty_for_a_member_without_manage_project(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _api_and_agent_windows(client, db_session, w)
    resp = await client.get(
        f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api", headers=await _jwt(client, w.member)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"total_count": 0, "offset": 0, "limit": 25, "items": []}


async def test_kind_api_lists_only_windows_with_audit_rows_in_the_project(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _api_and_agent_windows(client, db_session, w)
    # The manager of Q sees nothing of the bot's key use in P.
    resp = await client.get(
        f"/api/v1/projects/{w.q.key}/agent-sessions/?kind=api", headers=await _jwt(client, w.q_manager)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["total_count"] == 0

    # Once the same window writes in Q, it is Q's too.
    await _create_issue(client, w, w.q, CURL)
    resp = await client.get(
        f"/api/v1/projects/{w.q.key}/agent-sessions/?kind=api", headers=await _jwt(client, w.q_manager)
    )
    assert resp.json()["total_count"] == 1


async def test_a_hidden_project_and_a_key_limited_elsewhere_get_404(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _api_and_agent_windows(client, db_session, w)
    url = f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api"
    assert (await client.get(url, headers=await _jwt(client, w.q_manager))).status_code == 404
    limited = {"Authorization": f"Bearer {w.manager_q_key}"}
    assert (await client.get(url, headers=limited)).status_code == 404
    assert (
        await client.get(f"/api/v1/projects/{w.q.key}/agent-sessions/?kind=api", headers=limited)
    ).status_code == 200


async def test_an_api_client_window_has_no_detail_page(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    api, agent = await _api_and_agent_windows(client, db_session, w)
    await _web_login(client, w.manager)
    base = f"/projects/{w.p.key}/agent-sessions/by-connection"
    # An API client window belongs to no agent session; the agent's window leads to its session.
    assert (await client.get(f"{base}/{api.id}/")).status_code == 404
    found = await client.get(f"{base}/{agent.id}/")
    assert found.status_code == 303
    assert (await client.get(found.headers["location"])).status_code == 200


async def test_the_list_query_count_does_not_grow_with_api_client_windows(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    from sqlalchemy import event

    from specivo.services.agent_work_session_reads import list_for_project

    await _api_and_agent_windows(client, db_session, w)

    async def count() -> tuple[int, int]:
        statements: list[str] = []

        def _count(conn, cursor, statement, *args) -> None:  # type: ignore[no-untyped-def]
            statements.append(statement)

        clear_role_cache(db_session)
        engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(engine, "before_cursor_execute", _count)
        try:
            page = await list_for_project(db_session, w.p, w.manager)
        finally:
            event.remove(engine, "before_cursor_execute", _count)
        return page.total, len([x for x in statements if not x.lstrip().upper().startswith(("SAVEPOINT", "RELEASE"))])

    few_total, few_queries = await count()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            AgentSession(
                api_key_id=w.bot_key_id,
                user_id=w.bot.id,
                client_type="rest",
                client_kind=CLIENT_KIND_API,
                started_at=now,
                last_activity_at=now,
            )
            for _ in range(5)
        ]
    )
    await db_session.flush()
    many_total, many_queries = await count()
    assert few_total == many_total == 1
    assert many_queries == few_queries


# ---------------------------------------------------------------------------
# Web page
# ---------------------------------------------------------------------------


async def _web_login(client: AsyncClient, user: User) -> None:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.set("access_token", resp.json()["access_token"])


async def test_web_list_shows_api_clients_under_the_kind_filter_for_a_manager(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    api, _agent = await _api_and_agent_windows(client, db_session, w)
    await _web_login(client, w.manager)
    page = await client.get(f"/projects/{w.p.key}/agent-sessions/")
    assert page.status_code == 200
    assert 'data-testid="as-kind"' in page.text
    assert page.text.count('class="sp-asl-parent"') == 1
    assert "apc-ci-key" not in page.text

    page = await client.get(f"/projects/{w.p.key}/agent-sessions/?kind=api")
    assert page.status_code == 200
    assert 'data-testid="as-api-table"' in page.text
    assert f'data-session-id="{api.id}"' in page.text
    assert 'class="sp-asl-parent"' not in page.text
    assert "apc-ci-key" in page.text


async def test_web_list_kind_api_is_empty_for_a_member(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    api, _agent = await _api_and_agent_windows(client, db_session, w)
    await _web_login(client, w.member)
    page = await client.get(f"/projects/{w.p.key}/agent-sessions/?kind=api")
    assert page.status_code == 200
    assert 'data-testid="as-kind"' not in page.text
    assert 'data-testid="as-api-table"' not in page.text
    assert f'data-session-id="{api.id}"' not in page.text
    assert "apc-ci-key" not in page.text


# ---------------------------------------------------------------------------
# The issue Agents tab and the dashboard
# ---------------------------------------------------------------------------


async def test_agents_tab_and_dashboard_leave_api_client_windows_out(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    created = await _create_issue(client, w, w.p, CURL)
    await _create_issue(client, w, w.p, {**CURL, "X-Agent-Session-Id": "apc-run-2"})
    api, agent = await _windows(db_session, w)
    issue = (
        await db_session.execute(select(Issue).options(selectinload(Issue.status)).where(Issue.id == created["id"]))
    ).scalar_one()
    # Even a window that names an issue stays off the tab while it is an API client.
    for row in (api, agent):
        row.issue_id = issue.id
        row.last_activity_at = datetime.now(UTC)
    await db_session.commit()
    agent_session_id = await _link(db_session, w, issue.id, "apc-run-2")

    resp = await client.get(f"/api/v1/issues/{created['key']}/agent-sessions/", headers=await _jwt(client, w.manager))
    assert resp.status_code == 200, resp.text
    listed = {sid for item in resp.json()["items"] for sid in item["session_ids"]}
    assert agent.id in listed
    assert api.id not in listed

    for viewer in (w.manager, w.bot):
        scope = await dashboard_service.load_scope(db_session, viewer)
        views, total = await dashboard_service.active_sessions(db_session, scope)
        # The dashboard lists agent sessions (the read model), which API client windows never are.
        assert [v.id for v in views] == [agent_session_id]
        assert total == 1
        flags = await dashboard_service.issue_flags(db_session, scope, [issue], datetime.now(UTC).date())
        assert flags[issue.id]["agent"] is True

    # With only the API client window on it, the issue shows no agent at work.
    agent.issue_id = None
    await db_session.commit()
    scope = await dashboard_service.load_scope(db_session, w.manager)
    flags = await dashboard_service.issue_flags(db_session, scope, [issue], datetime.now(UTC).date())
    assert flags[issue.id]["agent"] is False


async def test_kind_api_counts_only_the_calls_in_the_project(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await _create_issue(client, w, w.p, CURL)
    for _ in range(3):
        await _create_issue(client, w, w.q, CURL)
    [window] = await _windows(db_session, w)
    assert window.tool_call_count == 4

    jwt = await _jwt(client, w.manager)
    p_body = (await client.get(f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api", headers=jwt)).json()
    q_body = (await client.get(f"/api/v1/projects/{w.q.key}/agent-sessions/?kind=api", headers=jwt)).json()
    [p_item], [q_item] = p_body["items"], q_body["items"]
    assert (p_item["id"], p_item["tool_call_count"]) == (window.id, 1)
    assert (q_item["id"], q_item["tool_call_count"]) == (window.id, 3)
    # First and last use are those of the project's calls: P's one call is before Q's three.
    assert p_item["started_at"] == p_item["last_activity_at"]
    assert q_item["last_activity_at"] >= q_item["started_at"] >= p_item["last_activity_at"]

    await _web_login(client, w.manager)
    page = await client.get(f"/projects/{w.p.key}/agent-sessions/?kind=api")
    assert f'data-session-id="{window.id}"' in page.text


async def test_kind_api_pages(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    keys = ApiKeyService()
    for n in range(3):
        _key, raw = await keys.create_key(db_session, user_id=w.bot.id, name=f"apc-page-{n}")
        await db_session.commit()
        resp = await client.post(
            f"/api/v1/projects/{w.p.key}/issues/",
            json={"project_key": w.p.key, "subject": "Apc page", "tracker_id": w.tracker_id},
            headers={"Authorization": f"Bearer {raw}", **CURL},
        )
        assert resp.status_code == 201, resp.text
    jwt = await _jwt(client, w.manager)
    url = f"/api/v1/projects/{w.p.key}/agent-sessions/?kind=api&limit=2"
    first = (await client.get(url, headers=jwt)).json()
    second = (await client.get(url + "&offset=2", headers=jwt)).json()
    assert first["total_count"] == second["total_count"] == 3
    assert len(first["items"]) == 2 and len(second["items"]) == 1
    names = [i["api_key_name"] for i in first["items"] + second["items"]]
    assert names == ["apc-page-2", "apc-page-1", "apc-page-0"]
