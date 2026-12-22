"""E2E: the Agents tab of an issue, opened from the issue page, its block at the mobile viewport, and the
work activity on the session page.

The connection is real: a service account calls the REST API with its key,
which opens a window (an API client, since it names no agent). The window is
then made an agent's, marked on the issue and given one tool-call row
straight in the database, because the browser suite has no MCP client; usage
and work activity go through the ingest endpoints, as the reporter sends
them. The agent sessions read model is then rebuilt with the CLI, as the
rebuild task would (the suite runs no Celery worker).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _db_value(sql: str, *args: object) -> object:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> object:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


def _rebuild(login: str) -> None:
    """Build the agent's read model rows, as the rebuild task would after the ingest and the marks."""
    result = subprocess.run(
        [sys.executable, "-m", "specivo.cli.rebuild_agent_sessions", "--apply", "--user", login],
        env={**os.environ},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _root_of(issue_id: int) -> int:
    """The session tree that worked on the issue: the id the Agents tab's block and the session page use."""
    root = _db_value(
        "SELECT root_id FROM agent_work_session_issues WHERE issue_id = $1 AND role = 'worked'"
        " ORDER BY last_at DESC LIMIT 1",
        issue_id,
    )
    assert root is not None
    return int(root)  # type: ignore[call-overload]


@pytest.fixture
def agent_issue(api_client: httpx.Client, admin_session_api: httpx.Client, e2e_server: str) -> dict:
    """An issue that a service account's session worked on, with one tool call."""
    project = create_project(api_client, prefix="IAE")
    key = project["key"]
    issue = create_issue(api_client, key, "Otter migration")
    login = f"iae-agent-{unique_key().lower()}"
    resp = api_client.post(
        "/api/v1/admin/users/",
        json={"login": login, "email": f"{login}@example.com", "display_name": "Otter bot", "is_service_account": True},
    )
    assert resp.status_code == 201, resp.text
    agent_id = resp.json()["id"]
    role_id = _db_value(
        'INSERT INTO roles (name, permissions) VALUES ($1, \'["view_issues", "log_ai_usage"]\'::jsonb) RETURNING id',
        f"Agent {key}",
    )
    resp = api_client.post(f"/api/v1/projects/{key}/members/", json={"user_id": agent_id, "role_ids": [role_id]})
    assert resp.status_code in (200, 201), resp.text
    # Minting a key for another account is session-only: the admin's browser session, not its token.
    resp = admin_session_api.post(f"/api/v1/admin/users/{agent_id}/api-keys/", json={"name": "otter key"})
    assert resp.status_code == 201, resp.text
    raw_key = resp.json()["raw_key"]

    resp = httpx.get(
        f"{e2e_server}/api/v1/projects/{key}/agent-sessions/",
        headers={"Authorization": f"Bearer {raw_key}", "User-Agent": "otter-agent/1.4"},
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    window_id = _db_value("SELECT id FROM agent_sessions WHERE user_id = $1", agent_id)
    # A REST window naming no agent is an API client; this one stands for an agent's MCP connection.
    _db_value(
        "UPDATE agent_sessions SET issue_id = $2, tool_call_count = 1, client_kind = 'agent', client_type = 'mcp'"
        " WHERE id = $1 RETURNING id",
        window_id,
        issue["id"],
    )
    _db_value(
        "INSERT INTO security_audit_logs (event_type, user_id, project_id, agent_session_id, details)"
        " VALUES ('issue_updated', $1, $2, $3, $4::jsonb) RETURNING id",
        agent_id,
        project["id"],
        window_id,
        json.dumps({"tool": "update_issue", "source": "mcp", "issue_ref": issue["key"]}),
    )
    _rebuild(login)
    return {
        "key": key,
        "issue_key": issue["key"],
        "issue_id": issue["id"],
        "window_id": window_id,
        "session_id": _root_of(issue["id"]),
        "raw_key": raw_key,
        "login": login,
    }


@pytest.fixture
def activity_issue(agent_issue: dict, e2e_server: str) -> dict:
    """The same session with usage and work activity sent through the two ingest endpoints, as the reporter does."""
    from datetime import UTC, datetime, timedelta

    client_session = f"otter-{agent_issue['window_id']}"
    _db_value(
        "UPDATE agent_sessions SET external_session_id = $2 WHERE id = $1 RETURNING id",
        agent_issue["window_id"],
        client_session,
    )
    now = datetime.now(UTC)
    day = now.date().isoformat()
    headers = {"Authorization": f"Bearer {agent_issue['raw_key']}"}
    usage_key = f"e2e-usage-{client_session}"
    resp = httpx.post(
        f"{e2e_server}/api/v1/ai-usage/ingest",
        headers=headers,
        json={
            "schema": "specivo.ai-usage.v1",
            "client": {"name": "ai-usage-reporter"},
            "records": [
                {
                    "idempotency_key": usage_key,
                    "tool": "claude-code",
                    "model": "claude-sonnet-4-5",
                    "session_id": client_session,
                    "usage_date": day,
                    "tokens": {"input": 100, "output": 20},
                    "project_key": agent_issue["key"],
                    "issue_ref": agent_issue["issue_key"],
                }
            ],
        },
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "created", resp.text

    def at(minutes: int) -> str:
        return (now - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")

    files = [
        {"path": f"src/otters/very/long/path/name_{i:02d}.py", "edits": 1, "added": 3, "removed": 1} for i in range(22)
    ]
    resp = httpx.post(
        f"{e2e_server}/api/v1/agent-activity/ingest",
        headers=headers,
        json={
            "schema": "specivo.agent-activity.v1",
            "client": {"name": "ai-usage-reporter"},
            "records": [
                {
                    "idempotency_key": f"e2e-activity-{client_session}",
                    "usage_key": usage_key,
                    "tool": "claude-code",
                    "session_id": client_session,
                    "usage_date": day,
                    "level": "commits",
                    "activity_version": 1,
                    "thread": None,
                    "thread_kind": "main",
                    "categories": {"edit": {"count": 22, "seconds": 600}, "test": {"count": 2, "seconds": 90}},
                    "files_changed": 22,
                    "lines_added": 66,
                    "lines_removed": 22,
                    "test_runs": {"count": 2, "failed": 1},
                    "timeline": [[at(40), at(30), "edit"], [at(25), at(20), "test"]],
                    "commands": [{"name": "pytest", "count": 2, "failed": 1}],
                    "files": files,
                    "files_outside": 0,
                    "commits": [
                        {
                            "sha": "32fe3796ff2245cb43d05a41280745a53a12bd54",
                            "branch": "feat/otter-count",
                            "subject": "feat: count the <otters>",
                            "committed_at": at(15),
                        }
                    ],
                }
            ],
        },
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "created", resp.text
    _rebuild(agent_issue["login"])
    return {**agent_issue, "session_id": _root_of(agent_issue["issue_id"])}


def test_agents_tab_shows_the_session(admin_page: Page, agent_issue: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{agent_issue['issue_key']}/")
    tab = admin_page.get_by_test_id("agents-tab-link")
    expect(tab.get_by_test_id("agents-tab-count")).to_have_text("1")
    tab.click()
    block = admin_page.locator(f'[data-testid="agent-block"][data-session-id="{agent_issue["session_id"]}"]')
    expect(block).to_be_visible()
    expect(block).to_contain_text("Otter bot")
    expect(block).to_contain_text("otter-agent 1.4")
    # A connection only session: one member, the session itself, linked to its page.
    expect(block.get_by_test_id("agent-member")).to_have_count(1)
    expect(block.get_by_test_id("agent-tool-calls")).to_contain_text("1")
    expect(block.get_by_test_id("as-timeline-row")).to_have_count(1)
    expect(block.get_by_test_id("as-timeline-row")).to_contain_text("update_issue")
    # An administrator sees every entry, so a block without usage says it is not reported yet.
    expect(block.get_by_test_id("agent-cost-pending")).to_be_visible()
    block.get_by_test_id("agent-open").click()
    expect(admin_page.get_by_test_id("as-header")).to_be_visible()
    tracker.assert_no_errors()


@pytest.mark.parametrize("viewport_name", ["mobile"], indirect=True)
def test_block_stacks_on_mobile(responsive_page: Page, viewport_name: str, agent_issue: dict) -> None:
    responsive_page.goto(f"/issue/{agent_issue['issue_key']}/agents/")
    block = responsive_page.get_by_test_id("agent-block")
    expect(block).to_be_visible()
    direction = block.locator(".sp-agent-block-head").evaluate("el => getComputedStyle(el).flexDirection")
    assert direction == "column", viewport_name
    assert responsive_page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
    ), "horizontal overflow at mobile"


def test_agents_tab_shows_the_work_activity(admin_page: Page, activity_issue: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{activity_issue['issue_key']}/")
    admin_page.get_by_test_id("agents-tab-link").click()
    block = admin_page.locator(f'[data-testid="agent-block"][data-session-id="{activity_issue["session_id"]}"]')
    expect(block.get_by_test_id("agent-steps")).to_contain_text("update_issue")
    work = block.get_by_test_id("agent-activity")
    expect(work).to_contain_text("On the agent's machine")
    expect(work.get_by_test_id("activity-chips").first.get_by_test_id("activity-chip")).to_have_count(2)
    expect(work.get_by_test_id("activity-bar")).to_be_visible()
    expect(work.get_by_test_id("activity-totals")).to_contain_text("22")
    commit = work.get_by_test_id("activity-commits").first.get_by_test_id("activity-commit")
    expect(commit).to_contain_text("32fe3796ff")
    expect(commit).to_contain_text("feat: count the <otters>")
    files = work.get_by_test_id("activity-file-list").first
    expect(files.locator('[data-testid="activity-file"]:visible')).to_have_count(20)
    # "Show more" loads the block's activity again, in place, with the next files.
    more = files.get_by_test_id("activity-files-more")
    expect(more).to_contain_text("Show more (20 of 22 shown)")
    more.click()
    expect(files.locator('[data-testid="activity-file"]:visible')).to_have_count(22)
    expect(files.get_by_test_id("activity-files-more")).to_have_count(0)
    expect(block.get_by_test_id("agent-steps")).to_contain_text("update_issue")
    expect(work.get_by_test_id("activity-commands")).to_contain_text("pytest")
    # One thread on one day: its entry is a line, its numbers are the block's.
    expect(work.get_by_test_id("activity-thread")).to_contain_text("Main thread")
    tracker.assert_no_errors()


@pytest.mark.parametrize("viewport_name", ["mobile"], indirect=True)
def test_work_activity_fits_on_mobile(responsive_page: Page, viewport_name: str, activity_issue: dict) -> None:
    responsive_page.goto(f"/issue/{activity_issue['issue_key']}/agents/")
    work = responsive_page.get_by_test_id("agent-activity")
    expect(work).to_be_visible()
    work.get_by_test_id("activity-spans").locator(":scope > summary").click()
    for width in (375, 390):
        responsive_page.set_viewport_size({"width": width, "height": 844})
        assert responsive_page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
        ), f"horizontal overflow at {width} px"


@pytest.fixture
def split_issue(activity_issue: dict, api_client: httpx.Client, e2e_server: str) -> dict:
    """The same session with usage and work activity on a second issue too, as one run on two issues."""
    from datetime import UTC, datetime

    second = create_issue(api_client, activity_issue["key"], "Otter census follow-up")
    client_session = f"otter-{activity_issue['window_id']}"
    day = datetime.now(UTC).date().isoformat()
    headers = {"Authorization": f"Bearer {activity_issue['raw_key']}"}
    usage_key = f"e2e-usage-2-{client_session}"
    resp = httpx.post(
        f"{e2e_server}/api/v1/ai-usage/ingest",
        headers=headers,
        json={
            "schema": "specivo.ai-usage.v1",
            "client": {"name": "ai-usage-reporter"},
            "records": [
                {
                    "idempotency_key": usage_key,
                    "tool": "claude-code",
                    "model": "claude-sonnet-4-5",
                    "session_id": client_session,
                    "usage_date": day,
                    "tokens": {"input": 50, "output": 10},
                    "project_key": activity_issue["key"],
                    "issue_ref": second["key"],
                }
            ],
        },
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    # The session is on the first issue, so the ingest puts the entry there; move it, as a person can.
    _db_value(
        "UPDATE ai_usage_entries SET issue_id = $2 WHERE idempotency_key = $1 RETURNING id", usage_key, second["id"]
    )
    resp = httpx.post(
        f"{e2e_server}/api/v1/agent-activity/ingest",
        headers=headers,
        json={
            "schema": "specivo.agent-activity.v1",
            "client": {"name": "ai-usage-reporter"},
            "records": [
                {
                    "idempotency_key": f"e2e-activity-2-{client_session}",
                    "usage_key": usage_key,
                    "tool": "claude-code",
                    "session_id": client_session,
                    "usage_date": day,
                    "level": "counts",
                    "activity_version": 1,
                    "thread": None,
                    "thread_kind": "main",
                    "categories": {"read": {"count": 5, "seconds": 60}},
                    "files_changed": 1,
                    "lines_added": 4,
                    "lines_removed": 0,
                }
            ],
        },
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"][0]["status"] == "created", resp.text
    _rebuild(activity_issue["login"])
    return {**activity_issue, "second_key": second["key"], "session_id": _root_of(activity_issue["issue_id"])}


def test_session_page_shows_the_work_activity(admin_page: Page, activity_issue: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{activity_issue['issue_key']}/agents/")
    tab_totals = admin_page.get_by_test_id("agent-activity").get_by_test_id("activity-totals").inner_text()
    admin_page.get_by_test_id("agent-open").click()
    work = admin_page.get_by_test_id("as-activity")
    expect(work).to_be_visible()
    expect(admin_page.get_by_role("heading", name="On the agent's machine")).to_be_visible()
    # The same numbers as the session's block on the issue's Agents tab.
    assert work.get_by_test_id("activity-totals").inner_text() == tab_totals
    expect(work.get_by_test_id("activity-bar")).to_be_visible()
    expect(work.get_by_test_id("activity-commits")).to_contain_text("feat: count the <otters>")
    # One issue: no split.
    expect(work.get_by_test_id("activity-by-issue")).to_have_count(0)
    tracker.assert_no_errors()


def test_session_page_splits_the_work_by_issue(admin_page: Page, split_issue: dict) -> None:
    admin_page.goto(f"/projects/{split_issue['key']}/agent-sessions/{split_issue['session_id']}/")
    split = admin_page.get_by_test_id("activity-by-issue")
    expect(split.get_by_test_id("activity-issue")).to_have_count(2)
    expect(split.get_by_test_id("activity-issue-link")).to_have_text(
        [split_issue["issue_key"], split_issue["second_key"]]
    )
    split.get_by_role("link", name=split_issue["second_key"]).click()
    expect(admin_page).to_have_url(re.compile(rf"/issue/{split_issue['second_key']}/$"))


@pytest.mark.parametrize("viewport_name", ["mobile"], indirect=True)
def test_session_page_activity_fits_on_mobile(responsive_page: Page, viewport_name: str, split_issue: dict) -> None:
    responsive_page.goto(f"/projects/{split_issue['key']}/agent-sessions/{split_issue['session_id']}/")
    work = responsive_page.get_by_test_id("as-activity")
    expect(work).to_be_visible()
    expect(work.get_by_test_id("activity-by-issue")).to_be_visible()
    work.get_by_test_id("activity-spans").locator(":scope > summary").click()
    for width in (375, 390):
        responsive_page.set_viewport_size({"width": width, "height": 844})
        assert responsive_page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
        ), f"horizontal overflow at {width} px"


def _measure(usage_key: str, start_minutes_ago: int, end_minutes_ago: int) -> None:
    """Give the usage entry *usage_key* one measured span, as the reporter's active time would."""
    _db_value(
        "UPDATE ai_usage_entries SET active_seconds = $2 * 60,"
        " active_spans = tstzmultirange(tstzrange(now() - make_interval(mins => $3), now() - make_interval(mins => $4),"
        " '[)')), active_time_version = 1 WHERE idempotency_key = $1 RETURNING id",
        usage_key,
        start_minutes_ago - end_minutes_ago,
        start_minutes_ago,
        end_minutes_ago,
    )


@pytest.fixture
def measured_issue(split_issue: dict) -> dict:
    """The split session with measured agent time on both issues: 40..20 and 15..10 minutes ago."""
    client_session = f"otter-{split_issue['window_id']}"
    _measure(f"e2e-usage-{client_session}", 40, 20)
    _measure(f"e2e-usage-2-{client_session}", 15, 10)
    return split_issue


def test_session_page_shows_the_measured_agent_time(admin_page: Page, measured_issue: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{measured_issue['key']}/agent-sessions/{measured_issue['session_id']}/")
    block = admin_page.get_by_test_id("as-agent-time")
    expect(block).to_be_visible()
    expect(admin_page.get_by_role("heading", name="Agent time (measured)")).to_be_visible()
    expect(block.get_by_test_id("as-agent-time-wall")).to_have_text("25 min")
    expect(block.get_by_test_id("as-agent-time-sum")).to_have_text("25 min")
    expect(block.get_by_test_id("as-agent-time-tool")).to_have_text("13 min")
    # The measured work began before the connection opened: the page says so.
    expect(admin_page.get_by_test_id("as-connection-beyond")).to_contain_text("connections to Specivo")
    expect(admin_page.get_by_test_id("activity-tool-time-note")).to_contain_text("time inside tool runs only")
    split = admin_page.get_by_test_id("activity-by-issue")
    expect(split.get_by_role("columnheader", name="Wall clock")).to_be_visible()
    expect(split.get_by_test_id("activity-issue-wall")).to_have_text(["20 min", "5 min"])
    tracker.assert_no_errors()

    # The first issue's Time tab: the same measured numbers as its row.
    admin_page.goto(f"/issue/{measured_issue['issue_key']}/#time")
    tab = admin_page.get_by_test_id("agent-time-block")
    expect(tab.get_by_test_id("agent-time-wall")).to_have_text("20 min")
    expect(tab.get_by_test_id("agent-time-sum")).to_have_text("20 min")


@pytest.mark.parametrize("viewport_name", ["mobile"], indirect=True)
def test_session_page_agent_time_fits_on_mobile(
    responsive_page: Page, viewport_name: str, measured_issue: dict
) -> None:
    responsive_page.goto(f"/projects/{measured_issue['key']}/agent-sessions/{measured_issue['session_id']}/")
    expect(responsive_page.get_by_test_id("as-agent-time")).to_be_visible()
    expect(responsive_page.get_by_test_id("activity-by-issue")).to_be_visible()
    for width in (375, 390):
        responsive_page.set_viewport_size({"width": width, "height": 844})
        assert responsive_page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
        ), f"horizontal overflow at {width} px"


@pytest.fixture
def subagents_issue(split_issue: dict, e2e_server: str) -> dict:
    """The split session with three subagents: two on the first issue, one on the second."""
    from datetime import UTC, datetime, timedelta

    client_session = f"otter-{split_issue['window_id']}"
    now = datetime.now(UTC)
    day = now.date().isoformat()

    def at(minutes: int) -> str:
        return (now - timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")

    records = []
    for n, (usage_key, agent_type) in enumerate(
        [
            (f"e2e-usage-{client_session}", "otter-reviewer"),
            (f"e2e-usage-{client_session}", "otter-tester"),
            (f"e2e-usage-2-{client_session}", "otter-scout"),
        ]
    ):
        records.append(
            {
                "idempotency_key": f"e2e-subagent-{n}-{client_session}",
                "usage_key": usage_key,
                "tool": "claude-code",
                "session_id": client_session,
                "usage_date": day,
                "level": "names",
                "activity_version": 1,
                "thread": f"{n:02d}" + "ab" * 15,
                "thread_kind": "subagent",
                "agent_type": agent_type,
                "categories": {"read": {"count": 2 + n, "seconds": 30}},
                "timeline": [[at(18 - n), at(12 - n), "read"]],
            }
        )
    resp = httpx.post(
        f"{e2e_server}/api/v1/agent-activity/ingest",
        headers={"Authorization": f"Bearer {split_issue['raw_key']}"},
        json={"schema": "specivo.agent-activity.v1", "client": {"name": "ai-usage-reporter"}, "records": records},
        timeout=10,
    )
    assert resp.status_code == 200, resp.text
    assert [r["status"] for r in resp.json()["results"]] == ["created"] * 3, resp.text
    _rebuild(split_issue["login"])
    return split_issue


@pytest.mark.parametrize("viewport_name", ["mobile"], indirect=True)
def test_block_lists_the_subagents_on_this_issue_on_mobile(
    responsive_page: Page, viewport_name: str, subagents_issue: dict
) -> None:
    tracker = ConsoleErrorTracker().attach(responsive_page)
    responsive_page.goto(f"/issue/{subagents_issue['issue_key']}/agents/")
    block = responsive_page.locator(f'[data-testid="agent-block"][data-session-id="{subagents_issue["session_id"]}"]')
    expect(block).to_be_visible()
    members = block.get_by_test_id("agent-member")
    # The main session and the two subagents that worked here; the third worked on the other issue.
    expect(members).to_have_count(3)
    expect(block.locator('[data-testid="agent-member"][data-kind="subagent"]')).to_have_count(2)
    expect(block.get_by_test_id("agent-members")).to_contain_text("otter-reviewer")
    expect(block.get_by_test_id("agent-members")).to_contain_text("otter-tester")
    expect(block.get_by_test_id("agent-members")).not_to_contain_text("otter-scout")
    others = block.get_by_test_id("agent-other-members")
    expect(others).to_have_text(re.compile(r"Part of a session with 1 other subagent"))
    expect(block.get_by_test_id("agent-cost")).to_contain_text("Cost on this issue")
    # The member table stacks into one card per member below 768 px.
    display = members.first.evaluate("el => getComputedStyle(el).display")
    assert display == "block", display
    for width in (375, 390):
        responsive_page.set_viewport_size({"width": width, "height": 844})
        assert responsive_page.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
        ), f"horizontal overflow at {width} px"
    # A subagent's link opens its own session page.
    block.locator('[data-testid="agent-member"][data-kind="subagent"]').first.get_by_test_id(
        "agent-member-link"
    ).click()
    expect(responsive_page.get_by_test_id("as-header")).to_be_visible()
    expect(responsive_page.get_by_text("Subagent of")).to_be_visible()
    tracker.assert_no_errors()
