"""The agent session page: "On the agent's machine", the reporter's work activity of the session.

- the section shows the same numbers as the session's block on the issue Agents tab;
- with activity on several issues, a split by issue links each issue the reader may see;
- rows of an issue the reader cannot see never count, a reader with ``own`` AI usage
  visibility sees none, a member without ``manage_project`` gets no page;
- a page without activity is unchanged;
- names are escaped text;
- the number of queries does not grow with the rows, threads, days or issues.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.integration.agent_activity_world import activity, entry_of, span
from tests.integration.agent_session_world import _usage
from tests.integration.agent_timeline_world import TimelineWorld, build_timeline_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_timeline_world(db_session, "ASP")
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def _url(world: TimelineWorld, session_id: int | None = None) -> str:
    return f"/projects/{world.w.p.key}/agent-sessions/{session_id or world.w.ws_live.id}/"


async def _page(client: AsyncClient, world: TimelineWorld, user: User | None = None) -> str:
    resp = await client.get(_url(world), cookies=_cookie(user or world.w.manager))
    assert resp.status_code == 200, resp.text
    return resp.text


def _part(html: str, testid: str) -> str:
    match = re.search(rf'<ul[^>]*data-testid="{testid}".*?</ul>', html, re.S)
    assert match, testid
    return match.group(0)


async def test_page_without_activity_is_unchanged(client: AsyncClient, world: TimelineWorld) -> None:
    html = await _page(client, world)
    assert 'data-testid="as-header"' in html
    assert 'data-testid="as-activity"' not in html
    assert "On the agent&#39;s machine" not in html and "On the agent's machine" not in html


async def test_same_numbers_as_the_issue_agents_tab(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    live = await entry_of(db_session, "asp-live")
    db_session.add_all(
        [
            activity(
                live,
                files_changed=3,
                lines_added=42,
                lines_removed=7,
                test_runs=4,
                test_runs_failed=1,
                subagents_spawned=2,
                categories={"edit": {"count": 5, "seconds": 300}, "test": {"count": 4, "seconds": 120}},
                timeline=[span(50, 40, "edit"), span(30, 25, "test")],
            ),
            activity(live, usage_date=live.usage_date - timedelta(days=1), files_changed=1, lines_added=5),
            activity(live, thread="s1", thread_kind="subagent", categories={"read": {"count": 7, "seconds": 30}}),
        ]
    )
    await db_session.commit()
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    # The ingest rebuilds the read model: the subagent thread becomes a member on the issue.
    await AgentWorkSessionService().rebuild(db_session, w.agent.id, "asp-live")
    await db_session.commit()
    html = await _page(client, world)
    assert 'data-testid="as-activity"' in html
    assert f'id="agent-activity-{w.ws_live.id}"' in html
    assert "reported by the ai-usage reporter" in html.lower()
    assert html.count('class="sp-agent-activity-seg') == 2
    assert html.count('data-testid="activity-thread"') == 2
    # One issue: no split.
    assert 'data-testid="activity-by-issue"' not in html

    resp = await client.get(
        f"/partials/issues/{w.pub.display_key}/agents/", params={"sub": "0"}, cookies=_cookie(w.manager)
    )
    assert resp.status_code == 200, resp.text
    tab = resp.text
    for testid in ("activity-totals", "activity-chips"):
        assert _part(html, testid) == _part(tab, testid)
    assert "+47" in _part(html, "activity-totals")


async def test_split_by_issue_links_each_visible_issue(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    on_priv = _usage(w.agent, w.p, w.priv, "0.10", external_session_id="asp-live")
    no_issue = _usage(w.agent, w.p, w.pub, "0.10", external_session_id="asp-live")
    no_issue.issue_id = None
    db_session.add_all([on_priv, no_issue])
    await db_session.flush()
    db_session.add_all(
        [
            activity(await entry_of(db_session, "asp-live"), lines_added=1),
            activity(on_priv, thread="p", categories={"edit": {"count": 2, "seconds": 600}}, lines_added=2),
            activity(no_issue, thread="n", lines_added=4),
        ]
    )
    await db_session.commit()
    html = await _page(client, world)
    assert 'data-testid="activity-by-issue"' in html
    assert html.count('data-testid="activity-issue"') == 3
    assert f'href="/issue/{w.priv.display_key}/" data-testid="activity-issue-link"' in html
    assert f'href="/issue/{w.pub.display_key}/" data-testid="activity-issue-link"' in html
    assert 'data-kind="none"' in html and "No issue" in html
    # The most time first.
    link = '/issue/{}/" data-testid="activity-issue-link"'
    assert html.index(link.format(w.priv.display_key)) < html.index(link.format(w.pub.display_key))


async def test_rows_of_a_hidden_issue_never_count(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    t, w = world, world.w
    role = Role(
        name="ASP AllUsage",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
        ai_usage_visibility="all",
    )
    lead = UserFactory.build(login="asp_lead_all", status="active")
    db_session.add_all([role, lead])
    await db_session.flush()
    member = Member(user_id=lead.id, project_id=w.p.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    on_child = _usage(w.agent, w.p, t.child_issue, "0.10", external_session_id="asp-live")
    db_session.add(on_child)
    await db_session.flush()
    db_session.add_all(
        [
            activity(await entry_of(db_session, "asp-live"), lines_added=1),
            activity(on_child, thread="t-child", lines_added=100),
        ]
    )
    await db_session.commit()
    clear_role_cache(db_session)

    manager_html = await _page(client, world)
    assert "+101" in _part(manager_html, "activity-totals")
    assert t.child_issue.display_key in manager_html

    html = await _page(client, world, lead)
    assert "+1</span>" in _part(html, "activity-totals")
    assert "+101" not in html and "+100" not in html
    assert 'data-testid="activity-by-issue"' not in html
    assert "hidden kitten" not in html


async def test_reader_with_own_visibility_sees_no_activity(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(activity(await entry_of(db_session, "asp-live"), lines_added=5))
    await db_session.commit()
    html = await _page(client, world, world.dev)
    assert 'data-testid="as-header"' in html
    assert 'data-testid="as-activity"' not in html


async def test_member_without_manage_project_gets_no_page(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(activity(await entry_of(db_session, "asp-live"), lines_added=5))
    await db_session.commit()
    resp = await client.get(_url(world), cookies=_cookie(world.w.member))
    assert resp.status_code == 403
    assert "as-activity" not in resp.text


async def test_names_and_subjects_are_escaped_text(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(
        activity(
            await entry_of(db_session, "asp-live"),
            level="commits",
            files_changed=1,
            details={
                "files": [{"path": 'src/<img src=x onerror="alert(1)">.py', "edits": 1, "added": 1, "removed": 0}],
                "commands": [{"name": "<script>", "count": 1, "failed": 0}],
                "commits": [{"sha": "e" * 40, "branch": "<svg onload=alert(2)>", "subject": "<i>x</i>"}],
            },
        )
    )
    await db_session.commit()
    html = await _page(client, world)
    for raw in ("<img src=x", "<script>", "<svg onload", "<i>x</i>"):
        assert raw not in html
    assert "src/&lt;img src=x onerror=&#34;alert(1)&#34;&gt;.py" in html
    assert 'href="src/' not in html


async def _count(client: AsyncClient, db: AsyncSession, url: str, cookies: dict[str, str]) -> tuple[int, str]:
    await client.get(url, cookies=cookies)
    statements: list[str] = []

    def _record(conn, cursor, statement, *args) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            statements.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _record)
    start = time.perf_counter()
    try:
        resp = await client.get(url, cookies=cookies)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    assert resp.status_code == 200, resp.text
    assert time.perf_counter() - start < 30
    return len(statements), resp.text


async def test_query_count_does_not_grow_with_rows_threads_days_or_issues(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    url = _url(world)
    cookies = _cookie(w.manager)
    live = await entry_of(db_session, "asp-live")
    on_priv = _usage(w.agent, w.p, w.priv, "0.10", external_session_id="asp-live")
    db_session.add(on_priv)
    await db_session.flush()
    db_session.add_all([activity(live), activity(on_priv, thread="p")])
    await db_session.commit()
    few, html_few = await _count(client, db_session, url, cookies)
    assert html_few.count('data-testid="activity-issue"') == 2

    extra_issue = _usage(w.agent, w.p, world.child_issue, "0.10", external_session_id="asp-live")
    db_session.add(extra_issue)
    await db_session.flush()
    rows = [activity(extra_issue, thread="x")]
    for days in range(1, 6):
        for thread in ("a", "b", "c"):
            rows.append(
                activity(
                    live,
                    level="commits",
                    thread=thread,
                    thread_kind="subagent",
                    usage_date=live.usage_date - timedelta(days=days),
                    details={"commits": [{"sha": f"{days}{thread}".ljust(40, "0"), "subject": "x"}]},
                )
            )
    db_session.add_all(rows)
    await db_session.commit()
    many, html_many = await _count(client, db_session, url, cookies)
    assert html_many.count('data-testid="activity-issue"') == 3
    assert html_many.count('data-testid="activity-thread"') == 6
    assert many == few, f"{few} vs {many}"
