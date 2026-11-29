"""GET /api/v1/issues/{ref}/agent-sessions/: an issue's agent session trees, their members on the issue and cost."""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_tree_world import thread_id
from tests.integration.issue_agents_world import IssueAgentsWorld, build_issue_agents_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_issue_agents_world(db_session, "AIA")
    clear_role_cache(db_session)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def _url(ref: str) -> str:
    return f"/api/v1/issues/{ref}/agent-sessions/"


async def test_list_for_a_manager(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(_url(w.a.display_key), params={"sub": "false"}, headers=_auth(tw.manager))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_count"] == 3
    items = {item["session_id"]: item for item in body["items"]}
    big = items[w.big.main.id]
    assert big["id"] == big["session_id"] == w.big.main.id
    assert big["stub"] is False
    assert big["session_ids"] == [w.big_window.id]
    assert big["user_login"] == tw.agent.login and big["service_account"] is True
    assert big["external_session_id"] == w.big.main.external_session_id
    assert big["client_types"] == ["mcp"]
    assert big["tool_calls"] == 3
    assert big["cost_scope"] == "issue"
    assert big["cost"]["entries"] == 1
    assert Decimal(big["cost"]["spend"]["amount"]) == Decimal("0.25")
    assert [m["id"] for m in big["members"]][0] == w.big.main.id
    assert {m["id"]: m["kind"] for m in big["members"]} == {
        w.big.main.id: "main",
        w.sub(0).id: "subagent",
        w.sub(1).id: "subagent",
    }
    assert sorted(big["children"]) == sorted([w.sub(0).id, w.sub(1).id])
    assert big["members_total"] == 3
    assert big["other_members"] == 3
    sub = next(m for m in big["members"] if m["id"] == w.sub(0).id)
    assert sub["agent_type"] == "otter-reviewer" and sub["thread"] == thread_id(0)
    assert sub["about_seconds"] and sub["tool_runs"] == 4 and sub["files_changed"] == 2
    assert big["work_activity"] is not None
    conn = items[w.conn.id]
    assert conn["session_ids"] == [w.conn_window.id] and conn["tool_calls"] == 1 and conn["cost"] is None


async def test_a_stub_root_returns_none_of_its_own_fields(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(_url(w.a.display_key), headers=_auth(tw.lead))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    item = next(i for i in body["items"] if i["session_id"] == w.hidden_parent.main.id)
    assert item["stub"] is True
    assert item["client_name"] is None and item["client_version"] is None and item["external_session_id"] is None
    assert item["session_ids"] == [] and item["client_types"] == [] and item["ended_at"] is None
    assert item["cost"] is None and item["tool_calls"] == 0
    [member] = item["members"]
    assert member["agent_type"] == "otter-scout" and member["wall_seconds"] is None
    assert w.hidden_parent.main.external_session_id not in resp.text


async def test_sub_issues_and_pagination(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    first = await client.get(_url(w.a.display_key), params={"sub": "true", "limit": 2}, headers=_auth(tw.manager))
    body = first.json()
    assert body["total_count"] == 3 and len(body["items"]) == 2
    rest = await client.get(
        _url(w.a.display_key), params={"sub": "true", "limit": 2, "offset": 2}, headers=_auth(tw.manager)
    )
    ids = [i["session_id"] for i in body["items"]] + [i["session_id"] for i in rest.json()["items"]]
    assert sorted(ids) == sorted([w.big.main.id, w.hidden_parent.main.id, w.conn.id])
    big = next(i for i in body["items"] + rest.json()["items"] if i["session_id"] == w.big.main.id)
    # With the sub-issues: c's and secret's subagents and usage join.
    assert big["members_total"] == 5 and big["other_members"] == 1 and big["cost"]["entries"] == 3
    lead = await client.get(_url(w.a.display_key), params={"sub": "true"}, headers=_auth(tw.lead))
    big = next(i for i in lead.json()["items"] if i["session_id"] == w.big.main.id)
    assert big["members_total"] == 4 and big["other_members"] == 1 and big["cost"]["entries"] == 2
    assert w.sub(3).id not in [m["id"] for m in big["members"]]


async def test_permissions(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(_url(w.a.display_key), headers=_auth(tw.member))
    assert resp.status_code == 403
    # An issue the caller cannot see is 404, whatever the permission.
    resp = await client.get(_url(w.secret.display_key), headers=_auth(tw.member))
    assert resp.status_code == 404
    resp = await client.get(_url(w.secret.display_key), headers=_auth(tw.lead))
    assert resp.status_code == 404


async def test_a_key_limited_to_another_project_reaches_nothing(
    client: AsyncClient, db_session: AsyncSession, world: IssueAgentsWorld
) -> None:
    from specivo.services.api_key_service import ApiKeyService

    w, tw = world, world.tw
    _key, raw = await ApiKeyService().create_key(
        session=db_session, user_id=tw.agent.id, name="aia-limited", scopes={"projects": [tw.q.key]}
    )
    await db_session.commit()
    limited = {"Authorization": f"Bearer {raw}"}
    # The issue is outside the key's limit: not found, as a private project.
    resp = await client.get(_url(w.a.display_key), headers=limited)
    assert resp.status_code == 404, resp.text
    # Inside the limit, the agent's sessions of P never show on Q's issue.
    resp = await client.get(_url(tw.q_issue.display_key), headers=limited)
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []


async def test_a_cost_cut_by_the_bound_says_so(
    client: AsyncClient, world: IssueAgentsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import specivo.services.agent_timeline_service as timeline_module

    w, tw = world, world.tw
    monkeypatch.setattr(timeline_module, "MAX_COST_ENTRIES", 1)
    resp = await client.get(_url(w.a.display_key), params={"sub": "true"}, headers=_auth(tw.manager))
    costs = [i["cost"] for i in resp.json()["items"] if i["cost"] is not None]
    # One entry priced for the page: the block that got it says the sum is cut, so do the others.
    assert [c["entries"] for c in costs] == [1]
    assert all(c["truncated"] is True for c in costs)
