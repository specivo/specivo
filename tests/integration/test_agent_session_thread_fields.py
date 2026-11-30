"""Exact time, cost and nesting per subagent on the agent session pages, REST and MCP.

From the optional activity record fields: ``active_seconds`` gives a subagent
its exact time (no "about"), ``parent_thread`` puts a subagent under the one
that started it, and ``models`` (``thread_usage``) gives its tokens and cost as
a breakdown of the session's usage.
"""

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
from tests.integration.agent_tree_world import Built, TreeWorld, build_tree_world, client_session, thread_id, usage_item

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TOP, MID, LEAF, PLAIN = thread_id(1), thread_id(2), thread_id(3), thread_id(4)


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "ATF", issues=4)
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _nested(db: AsyncSession, tw: TreeWorld) -> Built:
    """TOP started MID, MID started LEAF; PLAIN reports no optional field. All on issue 1, the main on issue 0."""
    built = await client_session(
        db,
        tw,
        "atf-nested",
        main_issues=[tw.issues[0]],
        subagents=[(TOP, tw.issues[1]), (MID, tw.issues[1]), (LEAF, tw.issues[1]), (PLAIN, tw.issues[1])],
        thread_fields={
            TOP: {"active_seconds": 420, "thread_usage": [usage_item(input=500, output=50)]},
            MID: {"active_seconds": 95, "parent_thread": TOP, "thread_usage": [usage_item(input=200, output=20)]},
            LEAF: {"active_seconds": 30, "parent_thread": MID},
        },
    )
    # The main thread used another model: the subagents' model has the one entry on issue 1 (1100 tokens, 0.25).
    built.entries[tw.issues[0].id].model = "lab-model-main"
    await db.commit()
    return built


async def test_rest_list_gives_exact_time_cost_and_depth(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _nested(db_session, tw)
    body = (await client.get(f"/api/v1/projects/{tw.p.key}/agent-sessions/", cookies=_cookie(tw.manager))).json()
    [item] = body["items"]
    children = {c["thread"]: c for c in item["children"]}
    top, mid, leaf, plain = children[TOP], children[MID], children[LEAF], children[PLAIN]

    assert (top["depth"], mid["depth"], leaf["depth"], plain["depth"]) == (1, 2, 3, 1)
    assert top["parent_id"] == built.main.id
    assert mid["parent_id"] == built.subagents[TOP].id and leaf["parent_id"] == built.subagents[MID].id
    # Tree order: each subagent is followed by the ones it started.
    order = [c["thread"] for c in item["children"]]
    assert order.index(MID) == order.index(TOP) + 1 and order.index(LEAF) == order.index(MID) + 1

    assert top["agent_time"] == {
        "wall_seconds": None,
        "active_seconds": 420,
        "measured_entries": None,
        "unmeasured_entries": None,
        "approximate": False,
    }
    assert plain["agent_time"]["approximate"] is True
    assert top["usage"]["breakdown"] is True and top["usage"]["entries"] == 0
    assert top["usage"]["tokens"] == 550
    assert [(Decimal(m["amount"]), m["currency"]) for m in top["usage"]["spend"]] == [(Decimal("0.125"), "USD")]
    assert [(Decimal(m["amount"]), m["currency"]) for m in top["usage"]["api_equivalent"]] == [
        (Decimal("0.125"), "USD")
    ]
    assert leaf["usage"] is None and plain["usage"] is None
    # The parent's totals stay the entries' totals; the children's breakdown never adds up to more.
    parent_spend = {m["currency"]: Decimal(m["amount"]) for m in item["usage"]["spend"]}
    said = sum(Decimal(m["amount"]) for c in item["children"] if c["usage"] for m in c["usage"]["spend"])
    assert item["usage"]["breakdown"] is False and said <= parent_spend["USD"]


async def test_rest_detail_of_a_subagent_lists_the_subagents_it_started(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _nested(db_session, tw)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    top = (await client.get(f"{base}{built.subagents[TOP].id}/", cookies=_cookie(tw.manager))).json()
    assert [c["id"] for c in top["children"]] == [built.subagents[MID].id]
    assert top["child_count"] == 1
    assert top["agent_time"]["active_seconds"] == 420 and top["agent_time"]["approximate"] is False
    assert top["usage"]["breakdown"] is True and top["usage"]["tokens"] == 550
    mid = (await client.get(f"{base}{built.subagents[MID].id}/", cookies=_cookie(tw.manager))).json()
    assert mid["parent"]["id"] == built.subagents[TOP].id
    # A nested subagent keeps its main row's client: the main row is visible.
    assert mid["external_session_id"] == "atf-nested" and mid["connections"] == []


async def test_web_list_indents_nested_subagents_and_shows_time_and_cost(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _nested(db_session, tw)
    resp = await client.get(f"/projects/{tw.p.key}/agent-sessions/", cookies=_cookie(tw.manager))
    assert resp.status_code == 200
    html = resp.text
    assert f'data-session-id="{built.subagents[MID].id}" data-depth="2"' in html
    assert f'data-session-id="{built.subagents[LEAF].id}" data-depth="3"' in html
    assert "sp-asl-depth-2" in html and "sp-asl-depth-3" in html
    assert 'data-testid="as-thread-time"' in html and "7 min" in html
    assert 'data-testid="as-about"' in html  # PLAIN: no measured seconds
    assert html.count('data-testid="as-breakdown"') == 2
    assert "550 tokens" in html and "$0.13" in html
    assert "in parent" in html  # LEAF and PLAIN sent no tokens


async def test_web_page_of_a_subagent_shows_its_breakdown_and_children(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _nested(db_session, tw)
    base = f"/projects/{tw.p.key}/agent-sessions/"
    html = (await client.get(f"{base}{built.subagents[TOP].id}/", cookies=_cookie(tw.manager))).text
    assert "Tokens and cost (breakdown of the session&#39;s usage)" in html or "breakdown of the session" in html
    assert 'data-testid="as-usage-breakdown"' in html and 'data-testid="as-breakdown-spend"' in html
    assert 'data-testid="as-thread-time-note"' in html and 'data-testid="as-about-note"' not in html
    assert f'data-testid="as-subagent-row" data-session-id="{built.subagents[MID].id}"' in html
    assert f"{base}{built.main.id}/#as-usage" in html
    leaf = (await client.get(f"{base}{built.subagents[LEAF].id}/", cookies=_cookie(tw.manager))).text
    assert 'data-testid="as-usage-in-parent"' in leaf and 'data-testid="as-usage-breakdown"' not in leaf
    plain = (await client.get(f"{base}{built.subagents[PLAIN].id}/", cookies=_cookie(tw.manager))).text
    assert 'data-testid="as-about-note"' in plain


async def test_the_issue_tab_gives_a_subagents_measured_seconds(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _nested(db_session, tw)
    body = (
        await client.get(f"/api/v1/issues/{tw.issues[1].display_key}/agent-sessions/", cookies=_cookie(tw.manager))
    ).json()
    members = {m["id"]: m for b in body["items"] for m in b["members"]}
    top, plain = members[built.subagents[TOP].id], members[built.subagents[PLAIN].id]
    assert (top["thread_seconds"], top["about_seconds"]) == (420, None)
    assert plain["thread_seconds"] is None and plain["about_seconds"]
