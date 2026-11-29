"""The REST session tree: parents with their children, the figures, the detail, by-connection.

- the list: ``kind``, ``identity``, ``match``, ``steps_basis``, ``agent_time`` (measured for a session,
  approximate for a subagent), ``usage``, ``work``, ``issues[].via``, ``child_count``,
  ``children_truncated``, ``children=false``; the same rows as the web list;
- the detail: ``days``, ``parent``, ``children``, a subagent's time "about";
- ``by-connection``: managers only, 404 for a window of no visible session;
- permissions: a member without ``view_ai_usage`` gets no figures and 403 on the detail; hidden issues are in no
  field; an API key limited to another project gets 404.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import bounded_log
from tests.integration.agent_session_world import rebuild_read_model
from tests.integration.agent_tree_world import Built, TreeWorld, build_tree_world, client_session, thread_id

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "TRA", issues=6)
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _json(client: AsyncClient, url: str, user: User, status: int = 200, **params: str) -> dict:
    resp = await client.get(url, params=params, cookies=_cookie(user))
    assert resp.status_code == status, resp.text
    return resp.json()


async def _session(db: AsyncSession, tw: TreeWorld) -> tuple[Built, AgentSession]:
    """A declared connection with one step on the first issue, the main thread on it, two visible subagents
    and one on the private issue; the main entry measured."""
    key, _raw = await ApiKeyService().create_key(session=db, user_id=tw.agent.id, name="tra-key")
    now = utcnow()
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="tra-client",
        client_version="3.1",
        external_session_id="tra-main",
        started_at=now - timedelta(hours=2),
        last_activity_at=now,
        tool_call_count=4,
    )
    db.add(window)
    await db.flush()
    db.add(
        bounded_log(
            {
                "event_type": "issue_viewed",
                "user_id": tw.agent.id,
                "project_id": tw.p.id,
                "agent_session_id": window.id,
                "details": {"tool": "show_issue", "source": "mcp", "issue_ref": tw.issues[0].display_key},
                "created_at": now - timedelta(minutes=3),
            }
        )
    )
    built = await client_session(
        db,
        tw,
        "tra-main",
        main_issues=[tw.issues[0]],
        subagents=[(thread_id(1), tw.issues[1]), (thread_id(2), tw.issues[2]), (thread_id(3), tw.secret)],
        agent_type="tra-reviewer",
    )
    entry = built.entries[tw.issues[0].id]
    entry.active_spans = [Range(now - timedelta(minutes=11), now - timedelta(minutes=1), bounds="[)")]
    entry.active_seconds = 600
    entry.active_time_version = 1
    await rebuild_read_model(db, tw.agent, ["tra-main"])
    await db.commit()
    return built, window


async def test_list_returns_the_tree_with_figures(client: AsyncClient, db_session: AsyncSession, tw: TreeWorld) -> None:
    built, _window = await _session(db_session, tw)
    body = await _json(client, f"/api/v1/projects/{tw.p.key}/agent-sessions/", tw.lead)
    [item] = body["items"]
    assert item["id"] == built.main.id and item["kind"] == "main"
    assert item["identity"] == "reporter" and item["match"] == "declared"
    assert item["steps_basis"] in ("thread_time", "connection")
    assert item["tool_call_count"] is None
    assert item["agent_time"] == {
        "wall_seconds": 600,
        "active_seconds": 600,
        "measured_entries": 1,
        # The visible subagents' entries are not measured; the private issue's is left out.
        "unmeasured_entries": 2,
        "approximate": False,
    }
    # The entries on the visible issues: the private issue's is left out.
    assert item["usage"]["entries"] == 3
    assert [(Decimal(m["amount"]), m["currency"]) for m in item["usage"]["spend"]] == [(Decimal("0.75"), "USD")]
    assert item["work"]["tool_runs"] > 0
    [link] = item["issues"]
    assert link["issue_ref"] == tw.issues[0].display_key and {"activity", "steps"} <= set(link["via"])
    # The subagent on the private issue is not a child for the lead.
    assert item["child_count"] == 2 and item["children_truncated"] is False
    children = {c["id"]: c for c in item["children"]}
    assert set(children) == {built.subagents[thread_id(1)].id, built.subagents[thread_id(2)].id}
    child = children[built.subagents[thread_id(1)].id]
    assert child["kind"] == "subagent" and child["parent_id"] == built.main.id
    assert child["agent_type"] == "tra-reviewer" and child["match"] is None
    assert child["agent_time"]["approximate"] is True and child["agent_time"]["wall_seconds"] is None
    assert child["agent_time"]["active_seconds"] > 0
    assert child["usage"] is None
    assert [i["issue_ref"] for i in child["issues"]] == [tw.issues[1].display_key]
    text = json.dumps(body)
    assert tw.secret.display_key not in text and tw.secret.subject not in text
    assert built.subagents[thread_id(3)].thread not in text

    light = await _json(client, f"/api/v1/projects/{tw.p.key}/agent-sessions/", tw.lead, children="false")
    [item] = light["items"]
    assert item["children"] == [] and item["child_count"] == 2


async def test_rest_list_has_the_web_lists_rows(client: AsyncClient, db_session: AsyncSession, tw: TreeWorld) -> None:
    built, _window = await _session(db_session, tw)
    await client_session(db_session, tw, "tra-other", main_issues=[tw.issues[3]], ago=30)
    for user in (tw.lead, tw.manager, tw.member):
        body = await _json(client, f"/api/v1/projects/{tw.p.key}/agent-sessions/", user)
        rest = {item["id"] for item in body["items"]} | {c["id"] for item in body["items"] for c in item["children"]}
        resp = await client.get(f"/projects/{tw.p.key}/agent-sessions/", cookies=_cookie(user))
        web = {int(i) for i in re.findall(r'data-session-id="(\d+)"', resp.text)}
        assert rest == web, user.login
    # The manager sees the private issue's subagent too.
    manager = await _json(client, f"/api/v1/projects/{tw.p.key}/agent-sessions/", tw.manager)
    ids = {c["id"] for item in manager["items"] for c in item["children"]}
    assert built.subagents[thread_id(3)].id in ids


async def test_member_gets_no_figures_and_no_detail(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built, window = await _session(db_session, tw)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    body = await _json(client, base, tw.member)
    [item] = body["items"]
    assert item["agent_time"] is None and item["usage"] is None and item["work"] is None
    assert all(c["agent_time"] is None and c["usage"] is None for c in item["children"])
    # Without view_ai_usage, via does not tell that usage or activity exists.
    for member in (item, *item["children"]):
        assert all(set(i["via"]) <= {"mark", "steps"} for i in member["issues"])
    assert (await _json(client, base, tw.member, kind="api"))["items"] == []
    for url in (f"{base}{built.main.id}/", f"{base}{built.main.id}/events/", f"{base}by-connection/{window.id}/"):
        resp = await client.get(url, cookies=_cookie(tw.member))
        assert resp.status_code == 403, url


async def test_detail_has_days_parent_and_children(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built, window = await _session(db_session, tw)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    detail = await _json(client, f"{base}{built.main.id}/", tw.lead)
    assert detail["days"] == [utcnow().date().isoformat()]
    assert detail["parent"] is None and detail["match"] == "declared"
    assert detail["child_count"] == 2 and {c["id"] for c in detail["children"]} == {
        built.subagents[thread_id(1)].id,
        built.subagents[thread_id(2)].id,
    }
    assert detail["agent_time"]["wall_seconds"] == 600 and detail["agent_time"]["approximate"] is False
    assert detail["usage"]["entries"] == 3
    assert [c["id"] for c in detail["connections"]] == [window.id]
    assert tw.secret.display_key not in json.dumps(detail)

    sub = built.subagents[thread_id(1)]
    sub_detail = await _json(client, f"{base}{sub.id}/", tw.lead)
    assert sub_detail["parent"] == {"id": built.main.id, "label": "tra-client 3.1"}
    assert sub_detail["agent_time"]["approximate"] is True and sub_detail["agent_time"]["active_seconds"] > 0
    assert sub_detail["usage"] is None and sub_detail["children"] == []
    assert sub_detail["days"] == [utcnow().date().isoformat()]
    # The subagent on the private issue is hidden from the lead.
    hidden = built.subagents[thread_id(3)]
    assert (await client.get(f"{base}{hidden.id}/", cookies=_cookie(tw.lead))).status_code == 404


async def test_by_connection(client: AsyncClient, db_session: AsyncSession, tw: TreeWorld) -> None:
    built, window = await _session(db_session, tw)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/by-connection/"
    assert await _json(client, f"{base}{window.id}/", tw.lead) == {
        "session_id": built.main.id,
        "session_ids": [built.main.id],
    }
    assert (await client.get(f"{base}99999999/", cookies=_cookie(tw.lead))).status_code == 404
    # The window's session is not one of the other project's.
    assert (
        await client.get(
            f"/api/v1/projects/{tw.q.key}/agent-sessions/by-connection/{window.id}/", cookies=_cookie(tw.agent)
        )
    ).status_code == 404


async def test_a_key_limited_to_another_project_reaches_nothing(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built, window = await _session(db_session, tw)
    _key, raw = await ApiKeyService().create_key(
        session=db_session, user_id=tw.agent.id, name="tra-limited", scopes={"projects": [tw.q.key]}
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    for url in (base, f"{base}{built.main.id}/", f"{base}by-connection/{window.id}/"):
        resp = await client.get(url, headers=headers)
        assert resp.status_code == 404, (url, resp.status_code)
    other = await client.get(f"/api/v1/projects/{tw.q.key}/agent-sessions/", headers=headers)
    assert other.status_code == 200 and other.json()["items"] == []
