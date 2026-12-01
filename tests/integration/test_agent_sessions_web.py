"""The project's agent session pages: the list of parents with their subagents, one session's page, its sections.

List:
- parents with their children, issue chips, measured time, cost, badges, the counts line;
- "Show N more subagents", the issue filter's marks and "N other subagents"; every child in the HTML (no JS);
- what a member and a manager who cannot see an issue see; empty states, the reporter hint, the rebuild notice.

Session page:
- a parent: header, Issues (with agent time per issue), Subagents, steps over all its connections, usage,
  connections; a subagent: "Subagent of", its thread's work only, usage in the parent; a "connection only" one;
- old window ids through ``by-connection``; 403 for a member, 404 for a hidden or unknown session;
- the view is audited with the window ids; the sections page in place.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import AgentWorkSessionIssue
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import bounded_log
from tests.integration.agent_session_world import SessionWorld, build_session_world
from tests.integration.agent_tree_world import TreeWorld, build_tree_world, client_session, thread_id

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_session_world(db_session, "ASW")
    clear_role_cache(db_session)


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "ASX", issues=16)
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, url: str, user: User, **params: str) -> str:
    resp = await client.get(url, params=params, cookies=_cookie(user))
    assert resp.status_code == 200, resp.text
    return resp.text


async def _big_tree(db: AsyncSession, tw: TreeWorld, external: str = "asx-big"):
    """30 subagents, two per public issue; the main thread on the first issue."""
    return await client_session(
        db, tw, external, main_issues=[tw.issues[0]], subagents=[(thread_id(n), tw.issues[n % 15]) for n in range(30)]
    )


def _measure(entry, minutes: int) -> None:
    now = utcnow().replace(microsecond=0)
    entry.active_spans = [Range(now - timedelta(minutes=minutes + 1), now - timedelta(minutes=1), bounds="[)")]
    entry.active_seconds = minutes * 60
    entry.active_time_version = 1


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


async def test_list_shows_a_parent_with_its_thirty_subagents(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _big_tree(db_session, tw)
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager)
    assert f'href="/projects/{tw.p.key}/agent-sessions/"' in html  # sidebar
    assert html.count('class="sp-asl-parent"') == 1
    assert f'data-session-id="{built.main.id}"' in html
    # Without JavaScript every child is in the page; with it the sixth on waits for "Show more".
    assert html.count('data-testid="as-child"') == 30
    assert html.count("sp-asl-beyond ") + html.count('sp-asl-beyond"') >= 25
    assert "Show 25 more subagents" in html
    assert "1 session" in html and "and 30 subagents" in html
    assert "ASX Robot" in html and "Service account" in html
    assert "otter-reviewer" in html
    # Three chips of the tree's issues, then "+12".
    assert 'data-testid="as-issues-more"' in html and "+12" in html
    assert "about 1 min" in html
    assert "in parent" in html
    assert "$3.75" in html  # 15 entries of 0.25
    assert f"/projects/{tw.p.key}/agent-sessions/{built.subagents[thread_id(0)].id}/" in html
    assert 'data-basis="reporter"' in html  # no connection matched
    assert "x-data='agentSessionTree({ id: " in html


async def test_issue_filter_marks_the_matching_subagents(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    await _big_tree(db_session, tw)
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager, issue=tw.issues[3].display_key)
    assert html.count('data-testid="as-matched"') == 2
    assert html.count("sp-asl-other") == 28
    assert "28 other subagents" in html
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager, issue="ZZNOPE-3")
    assert 'data-testid="as-empty"' in html and "No agent sessions match these filters." in html
    assert "Clear filters" in html


async def test_a_member_sees_no_links_times_or_costs(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _big_tree(db_session, tw)
    for entry in built.entries.values():
        _measure(entry, 10)
    await db_session.commit()
    manager = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager)
    assert 'data-testid="as-time"' in manager and 'data-testid="as-work"' in manager

    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.member)
    assert f'data-session-id="{built.main.id}"' in html
    assert 'data-testid="as-open"' not in html and 'data-testid="as-child-open"' not in html
    assert 'data-testid="as-time"' not in html
    assert 'data-testid="as-work"' not in html
    assert "$3.75" not in html and "about 1 min" not in html


async def test_a_reader_who_cannot_see_an_issue_sees_nothing_of_it(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    subagents = [(thread_id(n), tw.secret) for n in range(3)] + [(thread_id(9), tw.issues[1])]
    built = await client_session(db_session, tw, "asx-mixed", main_issues=[tw.issues[0]], subagents=subagents)
    manager = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager)
    assert tw.secret.display_key in manager and manager.count('data-testid="as-child"') == 4

    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.lead)
    assert tw.secret.display_key not in html and tw.secret.subject not in html
    assert html.count('data-testid="as-child"') == 1
    assert "and 1 subagent" in html
    for n in range(3):
        assert f'data-session-id="{built.subagents[thread_id(n)].id}"' not in html


async def test_connection_only_and_reporter_only_badges(
    client: AsyncClient, db_session: AsyncSession, world: SessionWorld
) -> None:
    w = world
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/", w.manager)
    assert f'data-session-id="{w.ws_hidden.id}"' in html
    assert 'data-basis="connection"' in html and "Connection only" in html
    assert "No reporter data matched this connection yet." in html
    # The root names the live session; it is a stub of its own (declared, no link), its child linked to pub.
    # A stub shows no identity, so no basis badge (as REST returns identity null for it).
    assert f'data-session-id="{w.ws_root.id}"' in html and f'data-session-id="{w.ws_live.id}"' in html
    assert 'data-basis="declared"' not in html


async def test_member_sees_the_visible_tree_only(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/", w.member)
    assert f'data-session-id="{w.ws_live.id}"' in html
    assert f'data-session-id="{w.ws_hidden.id}"' not in html
    assert w.priv.display_key not in html


async def test_reporter_hint_and_rebuild_notice(
    client: AsyncClient, world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    url = f"/projects/{w.p.key}/agent-sessions/"
    html = await _get(client, url, w.manager)
    # The live session has reporter usage: no hint.
    assert 'data-testid="as-reporter-hint"' not in html

    async def current(_db: AsyncSession) -> bool:
        return False

    monkeypatch.setattr("specivo.web.pages.agent_sessions.read_model_rebuilding", current)
    assert 'data-testid="as-rebuilding"' not in await _get(client, url, w.manager)

    html = await _get(client, url, w.manager)

    async def rebuilding(_db: AsyncSession) -> bool:
        return True

    monkeypatch.setattr("specivo.web.pages.agent_sessions.read_model_rebuilding", rebuilding)
    html = await _get(client, url, w.manager)
    assert "Agent sessions are being rebuilt; the list may be incomplete." in html


async def test_reporter_hint_when_no_session_has_reporter_data(
    client: AsyncClient, db_session: AsyncSession, world: SessionWorld
) -> None:
    w = world
    # A reader who sees only the connection only session (the manager sees the reporter one too).
    from specivo.models.agent_work_session import AgentWorkSessionIssue

    await db_session.execute(
        AgentWorkSessionIssue.__table__.delete().where(AgentWorkSessionIssue.work_session_id == w.ws_live.id)
    )
    await db_session.commit()
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/", w.manager)
    assert 'data-testid="as-reporter-hint"' in html
    assert "Subagents and measured time come from the ai-usage reporter." in html
    assert "agentSessionsHint" in html


async def test_empty_list_and_outsider(client: AsyncClient, tw: TreeWorld) -> None:
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager)
    assert 'data-testid="as-empty"' in html and "No agent sessions yet." in html
    resp = await client.get(f"/projects/{tw.p.key}/agent-sessions/", cookies=_cookie(tw.member))
    assert resp.status_code == 200
    outsider_resp = await client.get(f"/projects/{tw.q.key}/agent-sessions/", cookies=_cookie(tw.member))
    assert outsider_resp.status_code == 404


async def test_signed_out_reader_is_sent_to_login(client: AsyncClient, world: SessionWorld) -> None:
    resp = await client.get(f"/projects/{world.p.key}/agent-sessions/")
    assert resp.status_code in (302, 303)
    assert "/login/" in resp.headers["location"]


async def test_list_filters(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    url = f"/projects/{w.p.key}/agent-sessions/"
    html = await _get(client, url, w.manager, active="1")
    assert f'data-session-id="{w.ws_root.id}"' in html
    assert f'data-session-id="{w.ws_hidden.id}"' not in html
    html = await _get(client, url, w.manager, session="asw-live")
    assert f'data-session-id="{w.ws_live.id}"' in html and f'data-session-id="{w.ws_hidden.id}"' not in html
    html = await _get(client, url, w.manager, external_session_id="asw-live")
    assert f'data-session-id="{w.ws_live.id}"' in html


# ---------------------------------------------------------------------------
# The session page
# ---------------------------------------------------------------------------


async def test_parent_page_lists_every_issue_and_subagent(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _big_tree(db_session, tw)
    for entry in built.entries.values():
        _measure(entry, 4)
    await db_session.commit()
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/", tw.manager)
    assert html.count('data-testid="as-issue-row"') == 15
    # The first page of the subagents; the heading counts them all.
    assert html.count('data-testid="as-subagent-row"') == 20
    assert "Subagents (30)" in html
    # Agent time per issue, the Agent time block's split: 4 min on each.
    issues_table = html[html.index('data-testid="as-issues-table"') : html.index('id="as-subagents"')]
    assert issues_table.count(">4 min<") == 15
    assert 'data-testid="as-agent-time"' in html
    assert re.search(r'data-testid="as-agent-time-sum">\s*1 h', html)
    for thread, row in list(built.subagents.items())[:3]:
        assert f'href="/projects/{tw.p.key}/agent-sessions/{row.id}/"' in html
        assert thread
    assert 'data-testid="as-no-connection"' in html


async def test_subagent_page_shows_its_thread_only(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    built = await _big_tree(db_session, tw)
    child = built.subagents[thread_id(4)]
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{child.id}/", tw.manager)
    assert "Subagent of" in html
    assert f'href="/projects/{tw.p.key}/agent-sessions/{built.main.id}/" data-testid="as-parent-link"' in html
    assert thread_id(4)[:8] in html
    assert html.count('data-testid="as-issue-row"') == 1 and tw.issues[4].display_key in html
    assert "about 5 min" in html
    # Its own steps (none here: no connection), with the note on how steps reach a subagent.
    assert 'data-testid="as-steps-subagent-note"' in html and 'data-testid="as-thread-filter"' not in html
    assert "No steps were assigned to this subagent in this project." in html
    assert 'data-testid="as-usage-in-parent"' in html
    assert "Usage is reported per session, not per subagent." in html
    assert f'/agent-sessions/{built.main.id}/#as-usage"' in html
    # Its work activity is that thread's: one activity row, 4 tool runs.
    activity = html[html.index('data-testid="as-activity"') :]
    assert "4 tool runs" in activity or "4 runs" in activity or ">4<" in activity


async def test_a_session_over_three_connections_is_one_page(
    client: AsyncClient, db_session: AsyncSession, world: SessionWorld
) -> None:
    w = world
    now = utcnow()
    windows = [w.live]
    for n in range(2):
        again = AgentSession(
            api_key_id=w.live.api_key_id,
            user_id=w.agent.id,
            client_type="mcp",
            client_name="claude-code",
            client_version="2.1.0",
            connection_hash=f"{n}" * 64,
            external_session_id="asw-live",
            started_at=now - timedelta(minutes=30 - n * 10),
            last_activity_at=now - timedelta(minutes=25 - n * 10),
        )
        db_session.add(again)
        await db_session.flush()
        db_session.add(
            bounded_log(
                {
                    "event_type": "issue_updated",
                    "user_id": w.agent.id,
                    "project_id": w.p.id,
                    "agent_session_id": again.id,
                    "details": {"tool": f"update_issue_{n}", "source": "mcp", "issue_ref": w.pub.display_key},
                    "created_at": now - timedelta(minutes=26 - n * 10),
                }
            )
        )
        windows.append(again)
    await db_session.flush()
    from tests.integration.agent_session_world import rebuild_read_model

    await rebuild_read_model(db_session, w.agent, ["asw-live"])
    await db_session.commit()
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/", w.manager)
    assert html.count('data-testid="as-connection-row"') == 3
    for window in windows:
        assert f'data-window-id="{window.id}"' in html
    # Steps of all three: the live window's two (this project and project-less) and one each of the others.
    assert html.count('data-testid="as-timeline-row"') == 4
    assert "update_issue_0" in html and "update_issue_1" in html and "create_issue_asw" in html


async def test_connection_only_page(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/{w.ws_hidden.id}/", w.admin)
    assert 'data-testid="as-connection-hint"' in html
    assert w.priv.display_key in html
    assert f'data-window-id="{w.hidden.id}"' in html and "This connection" in html
    assert 'data-testid="as-timeline"' in html
    assert 'id="as-usage"' not in html


async def test_parent_page_header_timeline_usage_and_audit(
    client: AsyncClient, db_session: AsyncSession, world: SessionWorld
) -> None:
    w = world
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/", w.manager)
    assert 'data-testid="as-header"' in html
    assert "asw-live" in html
    assert f'href="/projects/{w.p.key}/agent-sessions/{w.ws_root.id}/" data-testid="as-parent-link"' in html
    assert f'href="/issue/{w.pub.display_key}/"' in html
    # Steps: this project's row and the project-less one, not the other project's or the project-less
    # row of a project tool (it names Q's issue).
    assert html.count('data-testid="as-timeline-row"') == 2
    assert "create_issue_asw" in html and "whoami" in html
    assert "search_asw" not in html and "show_issue" not in html and w.q_issue.display_key not in html
    # Usage: both entries of the client session id, the excluded one marked.
    assert html.count("data-entry-id=") == 2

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
    assert len(viewed) == 1
    assert viewed[0].details["agent_session_ids"] == [w.live.id]


async def test_steps_naming_a_hidden_issue_are_left_out(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    """A manager who cannot see a private issue sees neither its row, nor its steps, nor its time."""
    from specivo.services.api_key_service import ApiKeyService

    built = await client_session(
        db_session, tw, "asx-steps", main_issues=[tw.issues[0], tw.secret], subagents=[(thread_id(1), tw.secret)]
    )
    for entry in built.entries.values():
        _measure(entry, 6)
    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=tw.agent.id, name="asx-steps")
    now = utcnow()
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="claude-code",
        external_session_id="asx-steps",
        started_at=now - timedelta(hours=1),
        last_activity_at=now,
    )
    db_session.add(window)
    await db_session.flush()
    for issue in (tw.issues[0], tw.secret):
        db_session.add(
            bounded_log(
                {
                    "event_type": "issue_updated",
                    "user_id": tw.agent.id,
                    "project_id": tw.p.id,
                    "agent_session_id": window.id,
                    "details": {
                        "tool": f"update_{issue.sequence_number}",
                        "source": "mcp",
                        "issue_ref": issue.display_key,
                    },
                    "created_at": now - timedelta(minutes=3),
                }
            )
        )
    from tests.integration.agent_session_world import rebuild_read_model

    await rebuild_read_model(db_session, tw.agent, ["asx-steps"])
    await db_session.commit()
    url = f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/"
    manager = await _get(client, url, tw.manager)
    assert manager.count('data-testid="as-timeline-row"') == 2 and tw.secret.display_key in manager
    html = await _get(client, url, tw.lead)
    assert tw.secret.display_key not in html and tw.secret.subject not in html
    assert html.count('data-testid="as-timeline-row"') == 1
    assert html.count('data-testid="as-issue-row"') == 1
    assert 'data-testid="as-subagent-row"' not in html
    assert re.search(r'data-testid="as-agent-time-sum">\s*6 min', html)
    # The hidden subagent's page is not there for them.
    resp = await client.get(
        f"/projects/{tw.p.key}/agent-sessions/{built.subagents[thread_id(1)].id}/", cookies=_cookie(tw.lead)
    )
    assert resp.status_code == 404


async def test_page_and_partials_need_manage_project(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    for suffix in ("", "timeline/", "usage/"):
        resp = await client.get(
            f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/{suffix}", cookies=_cookie(w.member)
        )
        assert resp.status_code == 403
    resp = await client.get(f"/projects/{w.p.key}/agent-sessions/by-connection/{w.live.id}/", cookies=_cookie(w.member))
    assert resp.status_code == 403


async def test_unknown_hidden_or_foreign_sessions_are_404(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    for session_id in (987654321, w.ws_hidden.id):
        resp = await client.get(f"/projects/{w.p.key}/agent-sessions/{session_id}/", cookies=_cookie(w.member))
        assert resp.status_code in (403, 404)
    lead = w.manager
    resp = await client.get(f"/projects/{w.p.key}/agent-sessions/987654321/", cookies=_cookie(lead))
    assert resp.status_code == 404


async def test_by_connection_redirects_to_the_session(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    base = f"/projects/{w.p.key}/agent-sessions/"
    resp = await client.get(f"{base}by-connection/{w.live.id}/", cookies=_cookie(w.manager))
    assert resp.status_code == 303
    assert resp.headers["location"] == f"{base}{w.ws_live.id}/"
    resp = await client.get(f"{base}by-connection/{w.hidden.id}/", cookies=_cookie(w.manager))
    assert resp.headers["location"] == f"{base}{w.ws_hidden.id}/"
    # A window linked to nothing (the root's declares an id but links no issue): 404.
    resp = await client.get(f"{base}by-connection/{w.old.id}/", cookies=_cookie(w.manager))
    # The root is a stub for its visible child: it keeps its connections to itself.
    assert resp.status_code == 404
    resp = await client.get(f"{base}by-connection/987654321/", cookies=_cookie(w.manager))
    assert resp.status_code == 404


async def test_partials_render_alone(client: AsyncClient, world: SessionWorld) -> None:
    w = world
    url = f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/"
    html = await _get(client, f"{url}timeline/", w.manager)
    assert html.lstrip().startswith('<div class="card sp-as-timeline"')
    assert html.count('data-testid="as-timeline-row"') == 2
    html = await _get(client, f"{url}usage/", w.manager)
    assert html.lstrip().startswith('<div class="sp-as-usage"')


async def test_parent_outside_the_project_is_not_linked(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    await client_session(db_session, tw, "asx-far-parent", main_issues=[tw.q_issue])
    child = await client_session(db_session, tw, "asx-near", main_issues=[tw.issues[0]], parent="asx-far-parent")
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{child.main.id}/", tw.manager)
    # The parent is a stub here: it is linked (so the child has a place) but tells nothing of its work.
    assert 'data-testid="as-parent-link"' in html
    assert "asx-far-parent" not in html
    list_html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.manager)
    assert "asx-far-parent" not in list_html and tw.q_issue.display_key not in list_html
    assert "Parent session" in list_html
    parent_id = re.search(r'data-testid="as-parent-link">Session #(\d+)', html).group(1)
    stub = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{parent_id}/", tw.manager)
    assert "asx-far-parent" not in stub and tw.q_issue.display_key not in stub
    assert f'data-session-id="{child.main.id}"' in stub


async def _more_calls_and_usage(db: AsyncSession, w: SessionWorld, calls: int, entries: int) -> None:
    from tests.integration.agent_session_world import _usage

    now = utcnow()
    for i in range(calls):
        db.add(
            bounded_log(
                {
                    "event_type": "issue_listed",
                    "user_id": w.agent.id,
                    "project_id": w.p.id,
                    "agent_session_id": w.live.id,
                    "details": {"tool": f"list_issues_{i:02d}", "source": "mcp", "project_key": w.p.key},
                    "created_at": now - timedelta(seconds=i + 1),
                }
            )
        )
    for _ in range(entries):
        db.add(_usage(w.agent, w.p, w.pub, "0.10", external_session_id=w.live.external_session_id))
    await db.commit()


async def test_sections_page_in_place_above_twenty_items(
    client: AsyncClient, db_session: AsyncSession, world: SessionWorld
) -> None:
    w = world
    url = f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/"
    html = await _get(client, url, w.manager)
    assert 'data-testid="as-timeline-pager"' not in html and 'data-testid="as-usage-pager"' not in html

    await _more_calls_and_usage(db_session, w, calls=25, entries=22)
    html = await _get(client, url, w.manager)
    assert html.count('data-testid="as-timeline-row"') == 20
    assert 'data-testid="as-timeline-pager"' in html and "1–20 of 27" in html
    assert html.count("data-entry-id=") == 20
    assert 'data-testid="as-usage-pager"' in html and "1–20 of 24" in html
    assert f'hx-get="{url}timeline/?page=2"' in html
    assert f'hx-get="{url}usage/?usage_page=2"' in html
    assert f'href="{url}?usage_page=2"' in html

    older = await _get(client, f"{url}timeline/", w.manager, page="2")
    assert older.count('data-testid="as-timeline-row"') == 7 and "21–27 of 27" in older
    everything = await _get(client, f"{url}usage/", w.manager, usage_per_page="50")
    assert everything.count("data-entry-id=") == 24
    page = await _get(client, url, w.manager, usage_page="2", per_page="50")
    assert page.count('data-testid="as-timeline-row"') == 27 and page.count("data-entry-id=") == 4


async def _stub_world(db: AsyncSession, tw: TreeWorld):
    """A parent linked only to the private issue (hidden from the lead), one connection, a visible child."""
    from specivo.services.api_key_service import ApiKeyService
    from tests.integration.agent_session_world import rebuild_read_model

    key, _raw = await ApiKeyService().create_key(session=db, user_id=tw.agent.id, name="asx-stub")
    now = utcnow()
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="stub-client",
        client_version="9.9",
        external_session_id="asx-stub-parent",
        started_at=now - timedelta(hours=1),
        last_activity_at=now,
        tool_call_count=7,
    )
    db.add(window)
    await db.flush()
    db.add(
        bounded_log(
            {
                "event_type": "issue_listed",
                "user_id": tw.agent.id,
                "project_id": tw.p.id,
                "agent_session_id": window.id,
                "details": {"tool": "stub_tool_call", "source": "mcp", "project_key": tw.p.key},
                "created_at": now - timedelta(minutes=2),
            }
        )
    )
    parent = await client_session(db, tw, "asx-stub-parent", main_issues=[tw.secret])
    child = await client_session(db, tw, "asx-stub-child", main_issues=[tw.issues[0]], parent="asx-stub-parent")
    await rebuild_read_model(db, tw.agent, ["asx-stub-parent", "asx-stub-child"])
    await db.commit()
    return parent.main, child.main, window


async def test_a_stub_parent_tells_nothing_of_its_own_work(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    parent, child, window = await _stub_world(db_session, tw)
    manager = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{parent.id}/", tw.manager)
    assert "asx-stub-parent" in manager and f'data-window-id="{window.id}"' in manager and "stub_tool_call" in manager

    url = f"/projects/{tw.p.key}/agent-sessions/{parent.id}/"
    html = await _get(client, url, tw.lead)
    assert f'data-session-id="{child.id}"' in html
    for leak in (
        "asx-stub-parent",
        "stub-client",
        "stub_tool_call",
        f'data-window-id="{window.id}"',
        tw.secret.display_key,
    ):
        assert leak not in html, leak
    assert 'id="as-connections"' not in html and 'id="as-steps"' not in html
    timeline = await _get(client, f"{url}timeline/", tw.lead)
    assert "stub_tool_call" not in timeline

    child_page = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{child.id}/", tw.lead)
    assert "asx-stub-parent" not in child_page and "stub-client" not in child_page


async def test_steps_naming_a_hidden_issue_in_any_shape_are_left_out(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    from specivo.models.issue import IssueRefAlias
    from specivo.services.api_key_service import ApiKeyService
    from tests.integration.agent_session_world import rebuild_read_model

    built = await client_session(db_session, tw, "asx-shapes", main_issues=[tw.issues[0]])
    db_session.add(IssueRefAlias(old_project_key="ASXOLD", old_sequence_number=4, issue_id=tw.secret.id))
    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=tw.agent.id, name="asx-shapes")
    now = utcnow()
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        external_session_id="asx-shapes",
        started_at=now - timedelta(hours=1),
        last_activity_at=now,
    )
    db_session.add(window)
    await db_session.flush()
    secret, open_issue = tw.secret, tw.issues[0]
    shapes: dict[str, tuple[dict, dict]] = {
        "ref": ({"issue_ref": secret.display_key}, {}),
        "lower": ({"issue_ref": secret.display_key.lower()}, {}),
        "issue_key": ({"issue": secret.display_key}, {}),
        "issue_id": ({"issue_id": secret.id}, {}),
        "issue_num": ({"issue": secret.id}, {}),
        "id_list": ({"issue_ids": [open_issue.id, secret.id]}, {}),
        "key_list": ({"issues": [open_issue.display_key, secret.display_key]}, {}),
        "target": ({"target_ref": f"issue:{secret.display_key}"}, {}),
        "relation": ({"issue_ref": open_issue.display_key, "issue_to_key": secret.display_key}, {}),
        "alias": ({"issue_ref": "ASXOLD-4"}, {}),
        "resource": ({}, {"resource_type": "issue", "resource_id": secret.id}),
    }
    kept = {
        "kept_open": ({"issue_ref": open_issue.display_key, "issue_id": open_issue.id}, {}),
        "kept_other": ({"encoding": "UTF-8", "issue_count": secret.id}, {}),
    }
    for n, (name, (details, extra)) in enumerate({**shapes, **kept}.items()):
        db_session.add(
            bounded_log(
                {
                    "event_type": "issue_updated",
                    "user_id": tw.agent.id,
                    "project_id": tw.p.id,
                    "agent_session_id": window.id,
                    "details": {"tool": f"shape_{name}", "source": "mcp", **details},
                    "created_at": now - timedelta(seconds=n + 1),
                    **extra,
                }
            )
        )
    await rebuild_read_model(db_session, tw.agent, ["asx-shapes"])
    await db_session.commit()
    url = f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/"
    manager = await _get(client, url, tw.manager, per_page="50")
    assert manager.count('data-testid="as-timeline-row"') == len(shapes) + len(kept)
    html = await _get(client, url, tw.lead, per_page="50")
    for name in shapes:
        assert f"shape_{name}<" not in html, name
    for name in kept:
        assert f"shape_{name}<" in html, name
    api = await client.get(f"/api{url.replace('/projects/', '/v1/projects/')}events/", cookies=_cookie(tw.lead))
    assert api.status_code == 200, api.text
    assert {i["details"]["tool"] for i in api.json()["items"]} == {f"shape_{name}" for name in kept}


async def test_the_api_tells_nothing_of_a_stub_either(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    parent, child, window = await _stub_world(db_session, tw)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    resp = await client.get(base, cookies=_cookie(tw.lead))
    assert resp.status_code == 200, resp.text
    [item] = resp.json()["items"]
    assert item["id"] == parent.id
    for field in ("external_session_id", "client_name", "client_version", "tool", "agent_type", "client_type"):
        assert item[field] is None, field
    assert item["tool_call_count"] is None and item["issues"] == []
    [nested] = item["children"]
    assert nested["id"] == child.id and nested["parent_id"] == parent.id
    assert nested["parent_external_session_id"] is None
    assert "asx-stub-parent" not in resp.text and "stub-client" not in resp.text

    detail = await client.get(f"{base}{parent.id}/", cookies=_cookie(tw.lead))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["connections"] == [] and body["tool_call_count"] == 0
    assert body["external_session_id"] is None and body["client_name"] is None
    assert "asx-stub-parent" not in detail.text and "stub-client" not in detail.text
    events = await client.get(f"{base}{parent.id}/events/", cookies=_cookie(tw.lead))
    assert events.json()["total_count"] == 0
    child_detail = await client.get(f"{base}{child.id}/", cookies=_cookie(tw.lead))
    assert child_detail.json()["parent_external_session_id"] is None

    # The manager sees the parent's own work: its connection, counted as the steps they see.
    manager = (await client.get(f"{base}{parent.id}/", cookies=_cookie(tw.manager))).json()
    assert [c["id"] for c in manager["connections"]] == [window.id]
    assert manager["tool_call_count"] == 1 and manager["external_session_id"] == "asx-stub-parent"


async def test_a_middle_stub_two_levels_up_opens(client: AsyncClient, db_session: AsyncSession, tw: TreeWorld) -> None:
    """A root whose only visible work is a grandchild's: the root and the middle session both open."""
    top = await client_session(db_session, tw, "asx-top", main_issues=[tw.secret])
    middle = await client_session(db_session, tw, "asx-middle", main_issues=[tw.secret], parent="asx-top")
    leaf = await client_session(db_session, tw, "asx-leaf", main_issues=[tw.issues[0]], parent="asx-middle")
    listing = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.lead)
    assert f'data-session-id="{top.main.id}"' in listing
    top_page = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{top.main.id}/", tw.lead)
    assert f'data-session-id="{middle.main.id}"' in top_page
    middle_page = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{middle.main.id}/", tw.lead)
    assert f'data-session-id="{leaf.main.id}"' in middle_page


async def test_a_stub_shows_no_time_usage_work_or_own_times(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    """The reader sees a stub as an outline: nothing that only the hidden row knows, on any path."""
    parent, child, _window = await _stub_world(db_session, tw)
    # The parent's own row times are far from its child's visible work.
    parent.started_at = parent.started_at - timedelta(days=30)
    parent.last_activity_at = parent.started_at
    await db_session.commit()
    url = f"/projects/{tw.p.key}/agent-sessions/{parent.id}/"
    html = await _get(client, url, tw.lead)
    for absent in (
        'data-testid="as-agent-time"',
        'data-testid="as-activity"',
        'id="as-usage"',
        'data-testid="as-basis"',
    ):
        assert absent not in html, absent
    resp = await client.get(f"{url}usage/", cookies=_cookie(tw.lead))
    assert resp.status_code == 404

    api = (await client.get(f"/api/v1{url}", cookies=_cookie(tw.lead))).json()
    assert api["agent_time"] is None and api["work_activity"] is None and api["usage_entry_count"] == 0
    assert api["identity"] is None and api["ended_at"] is None and api["state"] == "idle"
    # Its times are the visible child's, never its own.
    child_api = (
        await client.get(f"/api/v1/projects/{tw.p.key}/agent-sessions/{child.id}/", cookies=_cookie(tw.lead))
    ).json()
    assert api["started_at"] == child_api["started_at"]
    assert api["last_activity_at"] == child_api["last_activity_at"]
    listed = (await client.get(f"/api/v1/projects/{tw.p.key}/agent-sessions/", cookies=_cookie(tw.lead))).json()
    [item] = listed["items"]
    assert item["started_at"] == child_api["started_at"] and item["identity"] is None
    # No figure, match or basis of its own in the list either (REST and web).
    for name in ("agent_time", "usage", "work", "match", "steps_basis", "client_type"):
        assert item[name] is None, name
    assert api["days"] == [] and api["match"] is None and api["steps_basis"] is None and api["usage"] is None
    web_list = await _get(client, f"/projects/{tw.p.key}/agent-sessions/", tw.lead)
    stub_row = web_list.split(f'data-session-id="{parent.id}"', 1)[1].split('data-testid="as-child"', 1)[0]
    assert "data-basis=" not in stub_row and "entry" not in stub_row

    # The manager, who sees the parent's issue, gets all of it.
    manager = await _get(client, url, tw.manager)
    assert 'data-testid="as-agent-time"' in manager or 'id="as-usage"' in manager


async def test_a_middle_stub_shows_its_descendants_times(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    top = await client_session(db_session, tw, "asx-t2", main_issues=[tw.secret], ago=600)
    middle = await client_session(db_session, tw, "asx-m2", main_issues=[tw.secret], parent="asx-t2", ago=500)
    leaf = await client_session(db_session, tw, "asx-l2", main_issues=[tw.issues[0]], parent="asx-m2", ago=5)
    base = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    leaf_api = (await client.get(f"{base}{leaf.main.id}/", cookies=_cookie(tw.lead))).json()
    for stub in (top.main, middle.main):
        body = (await client.get(f"{base}{stub.id}/", cookies=_cookie(tw.lead))).json()
        assert body["started_at"] == leaf_api["started_at"], stub
        assert body["external_session_id"] is None and body["tool"] is None
    top_page = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{top.main.id}/", tw.lead)
    assert "claude-code" not in top_page


async def test_every_path_shows_a_stub_as_an_outline_only(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    """A viewer who sees a session only as the parent of visible work gets nothing of it, on any web or REST path."""
    from specivo.services.api_key_service import ApiKeyService
    from tests.integration.agent_session_world import rebuild_read_model

    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=tw.agent.id, name="asx-outline")
    now = utcnow()
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="outline-client",
        client_version="7.7",
        external_session_id="asx-outline-parent",
        started_at=now - timedelta(days=40),
        last_activity_at=now - timedelta(days=40),
        tool_call_count=9,
    )
    db_session.add(window)
    await db_session.flush()
    db_session.add(
        bounded_log(
            {
                "event_type": "issue_listed",
                "user_id": tw.agent.id,
                "project_id": tw.p.id,
                "agent_session_id": window.id,
                "details": {"tool": "outline_secret_step", "source": "mcp", "project_key": tw.p.key},
                "created_at": now - timedelta(minutes=1),
            }
        )
    )
    # A step on the subagent's visible issue while only the subagent runs: assigned to it, but made over the
    # stub's connection, so neither the step nor its count is shown.
    db_session.add(
        bounded_log(
            {
                "event_type": "issue_updated",
                "user_id": tw.agent.id,
                "project_id": tw.p.id,
                "agent_session_id": window.id,
                "details": {"tool": "outline_sub_step", "source": "mcp", "issue_ref": tw.issues[1].display_key},
                "created_at": now - timedelta(minutes=5, seconds=30),
            }
        )
    )
    # The main thread worked on the private issue only; one subagent and a child session on visible ones.
    # The subagent reports exact time, tokens by model and a subagent of its own (optional activity fields):
    # its tokens and cost are a breakdown of the stub's usage, so not shown; its own time and nesting are.
    from tests.integration.agent_tree_world import usage_item

    parent = await client_session(
        db_session,
        tw,
        "asx-outline-parent",
        main_issues=[tw.secret],
        subagents=[(thread_id(91), tw.issues[1]), (thread_id(92), tw.issues[1]), (thread_id(93), tw.issues[1])],
        agent_type="outline-reviewer",
        thread_fields={
            thread_id(91): {"active_seconds": 4242, "thread_usage": [usage_item(input=771, output=6)]},
            thread_id(92): {"parent_thread": thread_id(91), "thread_usage": [usage_item(input=11, output=1)]},
            # A subagent under a subagent under the stub main: its parent's page and label share nothing either.
            thread_id(93): {"parent_thread": thread_id(92)},
        },
    )
    child = await client_session(
        db_session, tw, "asx-outline-child", main_issues=[tw.issues[0]], parent="asx-outline-parent"
    )
    await rebuild_read_model(db_session, tw.agent, ["asx-outline-parent", "asx-outline-child"])
    for row in (parent.main,):
        await db_session.refresh(row)
        row.started_at = now - timedelta(days=40)
    await db_session.commit()
    sub = parent.subagents[thread_id(91)]
    mid, leaf = parent.subagents[thread_id(92)], parent.subagents[thread_id(93)]
    hidden_values = [
        "asx-outline-parent",
        "outline-client",
        "outline_secret_step",
        "outline_sub_step",
        'data-thread-kind="',
        'data-testid="as-thread-filter"',
        "could not be assigned to a subagent",
        f'data-window-id="{window.id}"',
        tw.secret.display_key,
        tw.secret.subject,
        (now - timedelta(days=40)).date().isoformat(),
        # The subagents' breakdowns of the stub's usage.
        "777 tokens",
        "12 tokens",
        'data-testid="as-breakdown"',
        'data-testid="as-usage-breakdown"',
        "share of the session",
        '"breakdown":true',
        '"breakdown": true',
    ]
    cookies = _cookie(tw.lead)
    base = f"/projects/{tw.p.key}/agent-sessions/"
    pages = [
        base,
        f"{base}{parent.main.id}/",
        f"{base}{parent.main.id}/timeline/",
        f"{base}{sub.id}/",
        f"{base}{sub.id}/timeline/",
        f"{base}{mid.id}/",
        f"{base}{leaf.id}/",
        f"{base}{leaf.id}/timeline/",
        f"{base}{parent.main.id}/timeline/?thread=main",
        f"{base}{parent.main.id}/timeline/?thread=unassigned",
        f"{base}{parent.main.id}/timeline/?thread={sub.id}",
        f"{base}{parent.main.id}/?thread={sub.id}",
        f"{base}{child.main.id}/",
        f"{base}{child.main.id}/timeline/",
        f"{base}{child.main.id}/usage/",
        f"/api/v1{base}",
        f"/api/v1{base}{parent.main.id}/",
        f"/api/v1{base}{parent.main.id}/events/",
        f"/api/v1{base}{sub.id}/",
        f"/api/v1{base}{sub.id}/events/",
        f"/api/v1{base}{mid.id}/",
        f"/api/v1{base}{leaf.id}/",
        f"/api/v1{base}{leaf.id}/events/",
        f"/api/v1{base}{parent.main.id}/events/?thread={sub.id}",
        f"/api/v1{base}{child.main.id}/",
        f"/api/v1{base}{child.main.id}/events/",
        f"/api/v1{base}?children=false",
        # The issue Agents tab of the subagent's and the child session's issues, web and REST.
        f"/partials/issues/{tw.issues[1].display_key}/agents/",
        f"/issue/{tw.issues[1].display_key}/agents/",
        f"/partials/issues/{tw.issues[0].display_key}/agents/",
        f"/api/v1/issues/{tw.issues[1].display_key}/agent-sessions/",
        f"/api/v1/issues/{tw.issues[0].display_key}/agent-sessions/",
        # The dashboard's "Agents working now".
        "/",
    ]
    for url in pages:
        resp = await client.get(url, cookies=cookies)
        assert resp.status_code == 200, (url, resp.status_code)
        for value in hidden_values:
            assert value not in resp.text, (url, value)
    # A window id never leads to the stub that holds it (web redirect and REST).
    for url in (f"{base}by-connection/{window.id}/", f"/api/v1{base}by-connection/{window.id}/"):
        resp = await client.get(url, cookies=cookies, follow_redirects=False)
        assert resp.status_code == 404, url
    # The stub's and its subagent's usage are its own work: not there.
    for url in (f"{base}{parent.main.id}/usage/", f"{base}{sub.id}/usage/"):
        assert (await client.get(url, cookies=cookies)).status_code == 404, url
    # The subagent itself is visible and names itself; its parent's client and connections stay hidden.
    sub_api = (await client.get(f"/api/v1{base}{sub.id}/", cookies=cookies)).json()
    assert sub_api["agent_type"] == "outline-reviewer"
    # Its own thread's time is its own; its cost is the stub's usage, not shown. Its child is listed under it.
    assert sub_api["agent_time"]["active_seconds"] == 4242 and sub_api["agent_time"]["approximate"] is False
    assert sub_api["usage"] is None
    nested = parent.subagents[thread_id(92)]
    assert [c["id"] for c in sub_api["children"]] == [nested.id]
    assert all(c["usage"] is None for c in sub_api["children"])
    nested_api = (await client.get(f"/api/v1{base}{nested.id}/", cookies=cookies)).json()
    assert nested_api["usage"] is None and nested_api["external_session_id"] is None
    assert nested_api["connections"] == [] and nested_api["identity"] is None
    # Its parent is a subagent of the stub: opened by id, named by nothing it shares with the stub.
    assert nested_api["parent"] == {"id": sub.id, "label": None}
    leaf_api = (await client.get(f"/api/v1{base}{leaf.id}/", cookies=cookies)).json()
    assert leaf_api["parent"] == {"id": mid.id, "label": None}
    assert leaf_api["external_session_id"] is None and leaf_api["tool"] is None and leaf_api["usage"] is None
    assert leaf_api["parent_external_session_id"] is None
    assert sub_api["connections"] == [] and sub_api["client_type"] is None and sub_api["tool_call_count"] == 0
    # Its identity and end are its main row's (the stub's): not shown either.
    assert sub_api["identity"] is None and sub_api["ended_at"] is None and sub_api["steps_basis"] is None
    # Its steps are its stub main row's connection's: not counted for this reader, anywhere.
    assert sub_api["step_count"] == 0 and all(i["step_count"] == 0 for i in sub_api["issues"])
    listed = (await client.get(f"/api/v1{base}", cookies=cookies)).json()
    assert all(c["step_count"] == 0 for item in listed["items"] for c in item["children"] if c["id"] == sub.id)
    nested_items = [c for item in listed["items"] for c in item["children"] if c["id"] == nested.id]
    assert nested_items and all(c["usage"] is None and c["depth"] == 2 for c in nested_items)
    assert all(c["external_session_id"] is None for c in nested_items)
    leaf_item = next(c for item in listed["items"] for c in item["children"] if c["id"] == leaf.id)
    assert leaf_item["depth"] == 3 and leaf_item["parent_id"] == mid.id and leaf_item["tool"] is None
    # The subagent's usage is filed under the stub's client session: the stub shows none of it, nor its time.
    [stub_item] = [item for item in listed["items"] if item["id"] == parent.main.id]
    assert stub_item["usage"] is None and stub_item["agent_time"] is None and stub_item["work"] is None
    web_list = (await client.get(base, cookies=cookies)).text
    stub_row = web_list.split(f'data-session-id="{parent.main.id}"', 1)[1].split('data-testid="as-child"', 1)[0]
    assert "entry" not in stub_row and "entries" not in stub_row
    tab = (await client.get(f"/api/v1/issues/{tw.issues[1].display_key}/agent-sessions/", cookies=cookies)).json()
    assert all(m["step_count"] == 0 for b in tab["items"] for m in b["members"] if m["id"] == sub.id)
    # The manager sees the step on the subagent's page.
    manager_sub = await client.get(f"{base}{sub.id}/", cookies=_cookie(tw.manager))
    assert "outline_sub_step" in manager_sub.text
    # The manager sees the stub as a session: the subagents' breakdowns come back.
    manager_list = (await client.get(f"/api/v1{base}", cookies=_cookie(tw.manager))).json()
    manager_child = next(c for item in manager_list["items"] for c in item["children"] if c["id"] == sub.id)
    assert manager_child["usage"]["breakdown"] is True and manager_child["usage"]["tokens"] == 777
    # The manager, who sees the private issue, gets the parent's own work back.
    manager = await client.get(f"{base}{parent.main.id}/", cookies=_cookie(tw.manager))
    assert "asx-outline-parent" in manager.text and "outline_secret_step" in manager.text


async def test_the_dashboard_shows_a_stub_as_an_outline_only(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    """Agents working now: a root seen only for its visible members names no client and shows their times only."""
    from specivo.services import dashboard_service as dash
    from specivo.services.api_key_service import ApiKeyService
    from tests.integration.agent_session_world import rebuild_read_model

    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=tw.agent.id, name="asx-dash")
    now = utcnow()
    db_session.add(
        AgentSession(
            api_key_id=key.id,
            user_id=tw.agent.id,
            client_type="mcp",
            client_name="dash-secret-client",
            client_version="3.3",
            external_session_id="asx-dash-parent",
            started_at=now - timedelta(days=3),
            last_activity_at=now,
        )
    )
    await db_session.flush()
    parent = await client_session(
        db_session, tw, "asx-dash-parent", main_issues=[tw.secret], subagents=[(thread_id(77), tw.issues[1])], ago=1
    )
    await rebuild_read_model(db_session, tw.agent, ["asx-dash-parent"])
    sub = parent.subagents[thread_id(77)]
    await db_session.refresh(parent.main)
    await db_session.commit()

    lead_views, _total = await dash.active_sessions(db_session, await dash.load_scope(db_session, tw.lead))
    view = next(v for v in lead_views if v.id == parent.main.id)
    assert view.client_name is None and view.client_version is None
    # The times are the visible links' (the subagent's), never the row's own start three days ago.
    links = (
        (await db_session.execute(select(AgentWorkSessionIssue).where(AgentWorkSessionIssue.work_session_id == sub.id)))
        .scalars()
        .all()
    )
    assert view.started_at == min(link.first_at for link in links)
    assert view.last_activity_at == max(link.last_at for link in links)
    assert view.started_at > now - timedelta(days=1)
    html = (await client.get("/", cookies=_cookie(tw.lead))).text
    assert 'data-testid="dash-session"' in html and "dash-secret-client" not in html

    manager_views, _total = await dash.active_sessions(db_session, await dash.load_scope(db_session, tw.manager))
    view = next(v for v in manager_views if v.id == parent.main.id)
    assert view.client_name == "dash-secret-client"
