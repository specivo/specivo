"""The agent session page and REST detail: the session's measured agent time, and what each time figure means.

- the wall clock and agent time of a session that worked on one issue equal that issue's Time tab;
- the header says Started / Last activity are the connection's, and calls out work beyond them;
- the activity's times are labelled as time in tool runs; the "By issue" table gains the measured columns;
- a reader with ``own`` AI usage visibility sees no measured time, entries of hidden issues never count;
- a session without measured time shows no block; partly measured is said;
- the number of queries does not grow with entries or issues.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.integration.agent_activity_world import activity, entry_of, span
from tests.integration.agent_session_world import _usage
from tests.integration.agent_timeline_world import TimelineWorld, build_timeline_world
from tests.integration.test_agent_session_activity_web import _cookie, _count, _url

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_timeline_world(db_session, "AST")
    clear_role_cache(db_session)


def _measure(row: AiUsageEntry, *spans: tuple[int, int]) -> None:
    """Give *row* measured spans, as minutes ago ``(start, end)``."""
    now = utcnow().replace(microsecond=0)
    row.active_spans = [Range(now - timedelta(minutes=a), now - timedelta(minutes=b), bounds="[)") for a, b in spans]
    row.active_seconds = sum((a - b) * 60 for a, b in spans)
    row.active_time_version = 1


async def _two_measured_on_pub(db: AsyncSession, world: TimelineWorld) -> tuple[AiUsageEntry, AiUsageEntry]:
    """The live entry 50..40 min ago and a second one 45..30 min ago: 20 min wall clock, 25 min summed."""
    w = world.w
    live = await entry_of(db, "ast-live")
    _measure(live, (50, 40))
    second = _usage(w.agent, w.p, w.pub, "0.10", external_session_id="ast-live")
    second.model = "lab-model-2"
    _measure(second, (45, 30))
    db.add(second)
    await db.commit()
    return live, second


async def _page(client: AsyncClient, world: TimelineWorld, user: User | None = None) -> str:
    resp = await client.get(_url(world), cookies=_cookie(user or world.w.manager))
    assert resp.status_code == 200, resp.text
    return resp.text


def _text(html: str, testid: str) -> str:
    match = re.search(rf'data-testid="{testid}"[^>]*>(.*?)</', html, re.S)
    assert match, testid
    return match.group(1).strip()


async def _lead(db: AsyncSession, world: TimelineWorld) -> User:
    """A manager of the project who reads every AI usage entry but not the private issues."""
    role = Role(
        name="AST AllUsage",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
        ai_usage_visibility="all",
    )
    lead = UserFactory.build(login="ast_lead_all", status="active")
    db.add_all([role, lead])
    await db.flush()
    member = Member(user_id=lead.id, project_id=world.w.p.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)
    return lead


async def test_numbers_equal_the_issue_time_tab(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    await _two_measured_on_pub(db_session, world)
    html = await _page(client, world)
    assert 'data-testid="as-agent-time"' in html
    assert _text(html, "as-agent-time-wall") == "20 min"
    assert _text(html, "as-agent-time-sum") == "25 min"
    # Measured, nothing hidden from the manager.
    assert 'data-testid="as-agent-time-partly"' not in html
    assert 'data-testid="as-agent-time-partial-view"' not in html
    # Before "Related sessions" and the tool calls: near the top.
    assert html.index('data-testid="as-agent-time"') < html.index("Tool calls</h2>")

    resp = await client.get(
        f"/partials/issues/{w.pub.display_key}/agent-time/", params={"sub": "0"}, cookies=_cookie(w.manager)
    )
    assert resp.status_code == 200, resp.text
    assert _text(resp.text, "agent-time-wall") == _text(html, "as-agent-time-wall")
    assert _text(resp.text, "agent-time-sum") == _text(html, "as-agent-time-sum")

    api = await client.get(f"/api/v1{_url(world)}", cookies=_cookie(w.manager))
    assert api.status_code == 200, api.text
    agent_time = api.json()["agent_time"]
    assert agent_time["wall_seconds"] == 1200
    assert agent_time["active_seconds"] == 1500
    assert agent_time["measured_entries"] == 2 and agent_time["unmeasured_entries"] == 0
    assert agent_time["tool_seconds"] is None
    assert [(i["issue_key"], i["wall_seconds"]) for i in agent_time["issues"]] == [(w.pub.display_key, 1200)]
    issue_api = await client.get(
        f"/api/v1/issues/{w.pub.display_key}/agent-time/",
        params={"include_subissues": "false"},
        cookies=_cookie(w.manager),
    )
    assert issue_api.status_code == 200, issue_api.text
    assert issue_api.json()["wall_seconds"] == agent_time["wall_seconds"]
    assert issue_api.json()["active_seconds"] == agent_time["active_seconds"]


async def test_header_says_the_times_are_the_connections(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    html = await _page(client, world)
    note = _text(html, "as-connection-note")
    assert "describe this connection to Specivo, not the agent" in note
    assert 'data-testid="as-connection-beyond"' not in html

    # Work reported before this row started (the live row started an hour ago): another connection.
    live = await entry_of(db_session, "ast-live")
    _measure(live, (90, 80), (20, 10))
    await db_session.commit()
    html = await _page(client, world)
    assert "The client session used more than one connection" in _text(html, "as-connection-beyond")


async def test_tool_time_is_labelled_and_the_rest_is_outside_tool_runs(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    live, _second = await _two_measured_on_pub(db_session, world)
    db_session.add(
        activity(live, categories={"edit": {"count": 3, "seconds": 240}, "test": {"count": 1, "seconds": 60}})
    )
    await db_session.commit()
    html = await _page(client, world)
    assert _text(html, "as-agent-time-tool") == "5 min"
    assert _text(html, "as-agent-time-outside") == "20 min"
    assert "time inside tool runs only" in _text(html, "activity-tool-time-note")
    assert "in tool runs" in html
    # The time column of the threads and days says what it is; the bare "Time" header is gone.
    assert '<th class="sp-as-num">Time</th>' not in html

    api = (await client.get(f"/api/v1{_url(world)}", cookies=_cookie(world.w.manager))).json()
    assert api["agent_time"]["tool_seconds"] == 300


async def test_by_issue_table_gains_measured_columns(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    live, _second = await _two_measured_on_pub(db_session, world)
    on_priv = _usage(w.agent, w.p, w.priv, "0.10", external_session_id="ast-live")
    _measure(on_priv, (15, 5))
    only_measured = _usage(w.agent, w.p, world.child_issue, "0.10", external_session_id="ast-live")
    _measure(only_measured, (8, 6))
    db_session.add_all([on_priv, only_measured])
    await db_session.flush()
    db_session.add_all([activity(live, lines_added=1), activity(on_priv, thread="p", lines_added=2)])
    await db_session.commit()

    html = await _page(client, world)
    assert 'data-testid="activity-by-issue-note"' in html
    rows = re.findall(r'<tr data-testid="activity-issue".*?</tr>', html, re.S)
    assert len(rows) == 3
    by_key = {}
    for row in rows:
        key = re.search(r'data-testid="activity-issue-link">([^<]+)<', row).group(1)
        by_key[key] = (_text(row, "activity-issue-wall"), _text(row, "activity-issue-sum"))
    assert by_key[w.pub.display_key] == ("20 min", "25 min")
    assert by_key[w.priv.display_key] == ("10 min", "10 min")
    # Measured time but no activity: a row of its own, no tool time.
    assert by_key[world.child_issue.display_key] == ("2 min", "2 min")
    # The session's wall clock is its own union, not the sum of the rows.
    assert _text(html, "as-agent-time-wall") == "30 min"
    assert _text(html, "as-agent-time-sum") == "37 min"


async def test_hidden_issues_never_count_and_own_visibility_sees_none(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    await _two_measured_on_pub(db_session, world)
    on_child = _usage(world.w.agent, world.w.p, world.child_issue, "0.10", external_session_id="ast-live")
    _measure(on_child, (120, 60))
    db_session.add(on_child)
    await db_session.commit()

    manager = await _page(client, world)
    assert _text(manager, "as-agent-time-sum") == "1 h 25 min"

    lead = await _lead(db_session, world)
    html = await _page(client, world, lead)
    assert _text(html, "as-agent-time-wall") == "20 min"
    assert _text(html, "as-agent-time-sum") == "25 min"
    assert "hidden kitten" not in html
    api = (await client.get(f"/api/v1{_url(world)}", cookies=_cookie(lead))).json()
    assert api["agent_time"]["active_seconds"] == 1500
    assert [i["issue_key"] for i in api["agent_time"]["issues"]] == [world.w.pub.display_key]
    # The hidden issue's work does not reveal itself through the header either.
    assert 'data-testid="as-connection-beyond"' not in html

    own = await _page(client, world, world.dev)
    assert 'data-testid="as-agent-time"' not in own
    api_own = (await client.get(f"/api/v1{_url(world)}", cookies=_cookie(world.dev))).json()
    assert api_own["agent_time"] is None


async def test_without_measured_time_the_page_is_as_before(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    html = await _page(client, world)
    assert 'data-testid="as-agent-time"' not in html
    api = (await client.get(f"/api/v1{_url(world)}", cookies=_cookie(world.w.manager))).json()
    assert api["agent_time"] is None

    # Partly measured: an entry of the session without measured time.
    await _two_measured_on_pub(db_session, world)
    db_session.add(_usage(world.w.agent, world.w.p, world.w.pub, "0.10", external_session_id="ast-live"))
    await db_session.commit()
    html = await _page(client, world)
    assert "Partly measured: 1 usage entry has no measured time." in _text(html, "as-agent-time-partly")


async def test_query_count_does_not_grow_with_entries_or_issues(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    live, _second = await _two_measured_on_pub(db_session, world)
    on_priv = _usage(w.agent, w.p, w.priv, "0.10", external_session_id="ast-live")
    _measure(on_priv, (15, 5))
    db_session.add(on_priv)
    await db_session.flush()
    db_session.add_all([activity(live), activity(on_priv, thread="p")])
    await db_session.commit()
    few, html_few = await _count(client, db_session, _url(world), _cookie(w.manager))
    assert html_few.count('data-testid="activity-issue"') == 2

    rows = []
    for n in range(6):
        issue = world.child_issue if n % 2 else w.pub
        row = _usage(w.agent, w.p, issue, "0.10", external_session_id="ast-live")
        row.model = f"lab-model-{n + 3}"
        _measure(row, (60 - n * 5, 58 - n * 5))
        rows.append(row)
    db_session.add_all(rows)
    await db_session.commit()
    many, html_many = await _count(client, db_session, _url(world), _cookie(w.manager))
    assert html_many.count('data-testid="activity-issue"') == 3
    assert many == few, f"{few} vs {many}"


async def test_own_activity_on_a_hidden_issue_stays_out_of_the_measured_figures(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    """The reader's own activity on an issue they cannot see is listed as such, but never mixed into time figures."""
    from specivo.models.agent_session import AgentSession
    from specivo.services.api_key_service import ApiKeyService

    w, dev = world.w, world.dev
    now = utcnow()
    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=dev.id, name="ast-dev")
    own = AgentSession(
        api_key_id=key.id,
        user_id=dev.id,
        issue_id=w.pub.id,
        client_type="mcp",
        client_name="claude-code",
        connection_hash="d" * 64,
        external_session_id="ast-dev",
        started_at=now - timedelta(minutes=40),
        last_activity_at=now - timedelta(minutes=5),
    )
    db_session.add(own)
    on_pub = _usage(dev, w.p, w.pub, "0.10", external_session_id="ast-dev")
    _measure(on_pub, (30, 20))
    on_hidden = _usage(dev, w.p, world.child_issue, "0.10", external_session_id="ast-dev")
    _measure(on_hidden, (35, 25))
    db_session.add_all([on_pub, on_hidden])
    await db_session.flush()
    db_session.add_all(
        [
            activity(on_pub, categories={"edit": {"count": 1, "seconds": 60}}),
            activity(
                on_hidden,
                thread="h",
                categories={"edit": {"count": 9, "seconds": 600}},
                timeline=[span(200, 190, "edit")],
            ),
        ]
    )
    await db_session.commit()

    url = f"/projects/{w.p.key}/agent-sessions/{own.id}/"
    resp = await client.get(url, cookies=_cookie(dev))
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'data-kind="hidden"' in html
    assert _text(html, "as-agent-time-sum") == "10 min"
    assert _text(html, "as-agent-time-tool") == "1 min"
    assert _text(html, "as-agent-time-outside") == "9 min"
    # The hidden issue's timeline (hours before the connection) does not move the header's window.
    assert 'data-testid="as-connection-beyond"' not in html
    api = (await client.get(f"/api/v1{url}", cookies=_cookie(dev))).json()
    assert api["agent_time"]["tool_seconds"] == 60
    assert api["agent_time"]["active_seconds"] == 600
