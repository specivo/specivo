"""The Agents tab of an issue: one block per session tree that worked on the issue, from the issue links.

- a manager sees the tab with its count (the number of blocks) on the issue
  page, and the partial shows each block with the members that worked on the
  issue, the "other subagents" line, the steps and the cost on this issue;
- links go straight to the session pages, and every one of them opens for the
  reader who saw it on the tab;
- a stub root (the lead does not see its private issue) shows nothing of its own;
- a member without ``manage_project`` gets no tab and a 403; a reader who
  cannot see the issue gets a 404 first;
- the no-JS page and the sub-issue switch.
"""

from __future__ import annotations

import re

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.agent_work_session import AgentWorkSessionConnection
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import bounded_log
from specivo.testing.factories.user import UserFactory
from tests.integration.agent_tree_world import thread_id
from tests.integration.issue_agents_world import IssueAgentsWorld, build_issue_agents_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_issue_agents_world(db_session, "AIW")
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _block(html: str, root_id: int) -> str:
    start = html.index(f'data-testid="agent-block" data-session-id="{root_id}"')
    end = html.find('data-testid="agent-block"', start + 10)
    return html[start : end if end > 0 else len(html)]


async def test_issue_page_offers_the_tab_with_the_block_count(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(f"/issue/{w.a.display_key}/", cookies=_cookie(tw.manager))
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-testid="agents-tab-link"' in html
    # big, the hidden parent's tree and the connection only session; "other" only touched the issue.
    assert 'data-testid="agents-tab-count">3<' in html
    assert f'hx-get="/partials/issues/{w.a.display_key}/agents/"' in html
    # An issue no session worked on has no count.
    resp = await client.get(f"/issue/{tw.q_issue.display_key}/", cookies=_cookie(tw.manager))
    assert 'data-testid="agents-tab-count"' not in resp.text


async def test_issue_page_has_no_tab_for_a_member(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(f"/issue/{w.a.display_key}/", cookies=_cookie(tw.member))
    assert resp.status_code == 200, resp.text
    assert 'data-testid="agents-tab-link"' not in resp.text
    assert "/agents/" not in resp.text


async def test_partial_shows_the_members_on_this_issue(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(
        f"/partials/issues/{w.a.display_key}/agents/", params={"sub": "0"}, cookies=_cookie(tw.manager)
    )
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert html.count('data-testid="agent-block"') == 3
    big = _block(html, w.big.main.id)
    assert "AIW Robot" in big and "Service account" in big
    members = re.findall(r'data-testid="agent-member" data-session-id="(\d+)" data-kind="(\w+)"', big)
    assert members[0] == (str(w.big.main.id), "main")
    assert set(members[1:]) == {(str(w.sub(0).id), "subagent"), (str(w.sub(1).id), "subagent")}
    assert "otter-reviewer" in big
    # s2 (b), s3 (secret) and s4 (c): one line, to the session page.
    assert 'data-testid="agent-other-members"' in big
    assert "Part of a session with 3 other subagents" in big
    # Steps: those naming a, or none; never b's, c's or Q's.
    assert big.count('data-testid="as-timeline-row"') == 3
    assert "update_a" in big and "whoami_like" in big
    assert "update_b" not in big and "update_c" not in big and "far_tool" not in big
    # Cost on this issue: big's one entry on a.
    assert "Cost on this issue" in big
    assert 'data-testid="agent-cost-spend">$0.25<' in big
    # Links go to the session pages, not through by-connection.
    assert f'href="/projects/{tw.p.key}/agent-sessions/{w.big.main.id}/"' in big
    assert f'href="/projects/{tw.p.key}/agent-sessions/{w.sub(0).id}/"' in big
    assert "by-connection" not in html
    conn = _block(html, w.conn.id)
    assert "conn_update_a" in conn and "conn-cli" in conn


async def test_every_link_of_the_tab_opens_for_its_reader(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    for user in (tw.manager, tw.lead):
        html = (await client.get(f"/partials/issues/{w.a.display_key}/agents/", cookies=_cookie(user))).text
        urls = set(re.findall(r'href="(/projects/[^"]+/agent-sessions/\d+/)"', html))
        assert urls
        for url in urls:
            resp = await client.get(url, cookies=_cookie(user))
            assert resp.status_code == 200, (user.login, url)


async def test_a_stub_root_shows_nothing_of_its_own(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    hidden = w.hidden_parent.main
    lead = (await client.get(f"/partials/issues/{w.a.display_key}/agents/", cookies=_cookie(tw.lead))).text
    block = _block(lead, hidden.id)
    assert 'data-testid="agent-parent-stub"' in block
    assert hidden.external_session_id not in lead
    assert w.secret.display_key not in lead and w.secret.subject not in lead
    # Its subagent names itself; it shares nothing of the stub's client session (no cost line of it).
    assert "otter-scout" in block
    assert 'data-testid="agent-cost"' not in block
    manager = (await client.get(f"/partials/issues/{w.a.display_key}/agents/", cookies=_cookie(tw.manager))).text
    assert 'data-testid="agent-parent-stub"' not in _block(manager, hidden.id)


async def test_member_without_manage_project_gets_403(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    for url in (f"/partials/issues/{w.a.display_key}/agents/", f"/issue/{w.a.display_key}/agents/"):
        resp = await client.get(url, cookies=_cookie(tw.member))
        assert resp.status_code == 403, url


async def test_hidden_issue_is_404_before_the_permission(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(f"/partials/issues/{w.secret.display_key}/agents/", cookies=_cookie(tw.member))
    assert resp.status_code == 404
    resp = await client.get(f"/partials/issues/{w.secret.display_key}/agents/", cookies=_cookie(tw.lead))
    assert resp.status_code == 404


async def test_page_without_javascript_and_the_sub_issue_switch(client: AsyncClient, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    resp = await client.get(f"/issue/{w.a.display_key}/agents/", cookies=_cookie(tw.manager))
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-testid="agents-page"' in html
    assert 'data-testid="agents-scope"' in html
    big = _block(html, w.big.main.id)
    # With the sub-issues (the default): s3 (secret) and s4 (c) join; only s2 is another.
    assert f'data-session-id="{w.sub(4).id}"' in big and f'data-session-id="{w.sub(3).id}"' in big
    assert "Part of a session with 1 other subagent" in big
    assert f'href="/issue/{w.a.display_key}/agents/?sub=0"' in html

    resp = await client.get(f"/issue/{w.a.display_key}/agents/?sub=0", cookies=_cookie(tw.manager))
    assert f'data-session-id="{w.sub(4).id}"' not in resp.text


async def test_issue_without_sessions_shows_the_empty_state(client: AsyncClient, world: IssueAgentsWorld) -> None:
    tw = world.tw
    resp = await client.get(f"/partials/issues/{tw.q_issue.display_key}/agents/", cookies=_cookie(tw.agent))
    assert resp.status_code == 200, resp.text
    assert 'data-testid="agents-empty"' in resp.text


async def test_more_members_than_shown_link_to_the_session_page(
    client: AsyncClient, db_session: AsyncSession, world: IssueAgentsWorld
) -> None:
    from tests.integration.agent_tree_world import client_session

    w, tw = world, world.tw
    await client_session(
        db_session, tw, "aiw-many", main_issues=[w.b], subagents=[(thread_id(200 + n), w.b) for n in range(52)]
    )
    html = (await client.get(f"/partials/issues/{w.b.display_key}/agents/", cookies=_cookie(tw.manager))).text
    assert 'data-testid="agent-members-beyond"' in html
    assert "and 3 more on this issue" in html


async def test_a_typed_query_shows_to_the_agents_person_and_administrators_only(
    client: AsyncClient, db_session: AsyncSession, world: IssueAgentsWorld
) -> None:
    """The step itself stays; the tab's other reader is told neither the text nor for whom it was."""
    w, tw = world, world.tw
    admin = UserFactory.build(login="aiw_admin", status="active", is_admin=True)
    db_session.add(admin)
    window_id = await db_session.scalar(
        select(AgentWorkSessionConnection.agent_session_id)
        .where(AgentWorkSessionConnection.work_session_id == w.big.main.id)
        .limit(1)
    )
    typed = "who runs the otter merger"
    db_session.add(
        bounded_log(
            {
                "event_type": "search_query",
                "user_id": tw.agent.id,
                "project_id": tw.p.id,
                "agent_session_id": window_id,
                "details": {"tool": "who_knows", "source": "mcp", "query": typed, "on_behalf_of": tw.manager.id},
            }
        )
    )
    await db_session.commit()
    for user, shown in ((tw.lead, False), (tw.manager, True), (admin, True)):
        for url in (f"/partials/issues/{w.a.display_key}/agents/", f"/issue/{w.a.display_key}/agents/"):
            html = (await client.get(url, cookies=_cookie(user))).text
            assert "who_knows" in html, (user.login, url)
            assert (typed in html) is shown, (user.login, url)
            assert ("on_behalf_of" in html) is shown, (user.login, url)
