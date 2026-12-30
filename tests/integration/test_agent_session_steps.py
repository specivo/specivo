"""Specivo steps of a shared connection on the session page and in REST: each assigned to its thread.

One client session of the agent over one declared MCP connection. The main
thread works on its own, then waits while two subagents run in parallel:
``s1`` on ``issues[0]`` and ``s2`` on ``issues[1]``; later ``s3`` runs on the
private issue only (hidden from the lead). The steps:

- ``list_issues`` in P, by the main thread alone;
- ``update_issue`` on ``issues[0]`` when only s1 runs, and again during the overlap;
- ``add_comment`` on ``issues[1]`` during the overlap (s2's, by the issue);
- ``whoami`` during the overlap (no issue: left on the parent, contested);
- ``show_issue`` on the private issue when only s2 runs;
- ``whoami`` while only s3 runs (s3's; the lead does not see s3).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import AgentWorkSession, AgentWorkSessionIssue
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.agent_session_steps import StepWindows, read_step_rows
from specivo.services.agent_work_session_service import AgentWorkSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import bounded_log
from specivo.testing.factories.meeting import MeetingFactory
from specivo.testing.factories.user import UserFactory
from tests.integration.agent_tree_world import TreeWorld, build_tree_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EXTERNAL = "ast-steps-1"


@dataclass
class StepsWorld:
    tw: TreeWorld
    window: AgentSession
    raw_key: str
    main: AgentWorkSession
    subs: dict[str, AgentWorkSession]
    now: datetime

    @property
    def base(self) -> str:
        return f"/projects/{self.tw.p.key}/agent-sessions/"


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _entry(tw: TreeWorld, issue: Issue, now: datetime) -> AiUsageEntry:
    day = now.date()
    return AiUsageEntry(
        project_id=issue.project_id,
        issue_id=issue.id,
        user_id=tw.agent.id,
        reporter_user_id=tw.agent.id,
        source="manual",
        attribution_method="explicit",
        tool_slug="claude-code",
        provider="testlab",
        model="lab-model-1",
        usage_date=day,
        started_at=now - timedelta(minutes=70),
        ended_at=now - timedelta(minutes=10),
        request_count=1,
        input=1000,
        output=100,
        cost_type="api",
        priced_at=datetime(day.year, day.month, day.day, tzinfo=UTC),
        marginal_amount=Decimal("0.25"),
        marginal_currency="USD",
        api_equivalent_amount=Decimal("0.25"),
        api_equivalent_currency="USD",
        cost_basis="calculated",
        external_session_id=EXTERNAL,
    )


def _activity(entry: AiUsageEntry, thread: str | None, segments: list[list[str]], agent_type: str | None):
    kind = "subagent" if thread else "main"
    return AgentWorkActivity(
        user_id=entry.user_id,
        reporter_user_id=entry.reporter_user_id,
        idempotency_key=hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest(),
        usage_entry_id=entry.id,
        tool_slug=entry.tool_slug,
        external_session_id=EXTERNAL,
        thread=thread or "m",
        thread_kind=kind,
        usage_date=entry.usage_date,
        level="names" if agent_type else "counts",
        activity_version=1,
        categories={"mcp": {"count": 2, "seconds": 30}},
        timeline=segments,
        details={"agent_type": agent_type} if agent_type else {},
        files_changed=0,
    )


async def build_steps_world(db: AsyncSession, prefix: str) -> StepsWorld:
    tw = await build_tree_world(db, prefix, issues=3)
    now = utcnow().replace(microsecond=0)

    def ago(minutes: float) -> datetime:
        return now - timedelta(minutes=minutes)

    def seg(start: float, end: float, category: str = "mcp") -> list[str]:
        return [_iso(ago(start)), _iso(ago(end)), category]

    key, raw = await ApiKeyService().create_key(session=db, user_id=tw.agent.id, name=f"{prefix.lower()}-steps")
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="claude-code",
        client_version="2.1.0",
        connection_hash=hashlib.sha256(prefix.encode()).hexdigest(),
        external_session_id=EXTERNAL,
        started_at=ago(70),
        last_activity_at=ago(10),
        tool_call_count=7,
    )
    db.add(window)
    await db.flush()
    on_0, on_1, on_secret = (_entry(tw, issue, now) for issue in (tw.issues[0], tw.issues[1], tw.secret))
    db.add_all([on_0, on_1, on_secret])
    await db.flush()
    db.add_all(
        [
            _activity(on_0, None, [seg(60, 50, "edit"), seg(50, 20, "subagent")], None),
            _activity(on_0, "s1", [seg(45, 30)], "otter-reviewer"),
            _activity(on_1, "s2", [seg(40, 25)], "otter-writer"),
            _activity(on_secret, "s3", [seg(15, 12)], "otter-secret"),
        ]
    )

    def step(minutes: float, tool: str, issue: Issue | None = None, project: bool = True) -> None:
        details: dict[str, Any] = {"tool": tool, "source": "mcp"}
        if issue is not None:
            details["issue_ref"] = issue.display_key
        db.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": tw.agent.id,
                    "project_id": tw.p.id if project else None,
                    "agent_session_id": window.id,
                    "details": details,
                    "created_at": ago(minutes),
                }
            )
        )

    step(55, "list_issues")
    step(44, "update_issue", tw.issues[0])
    step(35, "update_issue", tw.issues[0])
    step(35, "add_comment", tw.issues[1])
    step(35, "whoami", project=False)
    step(27, "show_issue", tw.secret)
    step(13, "whoami", project=False)
    await db.flush()
    await AgentWorkSessionService().rebuild(db, tw.agent.id, EXTERNAL)
    await db.commit()
    rows = (
        (
            await db.execute(
                select(AgentWorkSession)
                .where(AgentWorkSession.user_id == tw.agent.id, AgentWorkSession.external_session_id == EXTERNAL)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    main = next(r for r in rows if r.thread is None)
    subs = {r.thread: r for r in rows if r.thread is not None}
    clear_role_cache(db)
    return StepsWorld(tw, window, raw, main, subs, now)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def sw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_steps_world(db_session, "AST")
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, url: str, user: User, **params: str) -> str:
    resp = await client.get(url, params=params, cookies=_cookie(user))
    assert resp.status_code == 200, resp.text
    return resp.text


async def _api(client: AsyncClient, url: str, user: User, **params: str) -> dict[str, Any]:
    resp = await client.get(
        url, params=params, headers={"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rows(html: str) -> list[str]:
    """The timeline rows of a page or partial, each as its HTML."""
    parts = html.split('data-testid="as-timeline-row"')[1:]
    return [part.split("</tr>")[0] for part in parts]


def _kinds(html: str) -> list[str]:
    return [row.split('data-thread-kind="')[1].split('"')[0] for row in _rows(html) if 'data-thread-kind="' in row]


# ---------------------------------------------------------------------------
# The stored counts
# ---------------------------------------------------------------------------


async def test_the_rebuild_assigns_steps_to_threads(sw: StepsWorld) -> None:
    assert {t: r.step_count for t, r in sw.subs.items()} == {"s1": 2, "s2": 2, "s3": 1}
    assert sw.main.step_count == 2  # list_issues, and the whoami nobody could be told apart for
    assert {r.steps_basis for r in [sw.main, *sw.subs.values()]} == {"thread_time"}


# ---------------------------------------------------------------------------
# Session page
# ---------------------------------------------------------------------------


async def test_the_parent_page_labels_each_step_with_its_thread(client: AsyncClient, sw: StepsWorld) -> None:
    html = await _get(client, f"{sw.base}{sw.main.id}/", sw.tw.manager)
    assert 'data-testid="as-thread-filter"' in html
    options = [o.split('data-thread="')[1].split('"')[0] for o in html.split('data-testid="as-thread-option"')[1:]]
    assert options[:3] == ["all", "main", "unassigned"]
    assert set(options[3:]) == {str(r.id) for r in sw.subs.values()}
    # Three subagents fit the first row: no "Show more".
    assert 'data-testid="as-thread-more"' not in html
    assert sorted(_kinds(html)) == sorted(
        ["main", "subagent", "subagent", "subagent", "unassigned", "subagent", "subagent"]
    )
    assert "1 step could not be assigned to a subagent." in html
    assert f'href="{sw.base}{sw.subs["s1"].id}/"' in html


async def test_the_thread_filter_lists_one_threads_steps(client: AsyncClient, sw: StepsWorld) -> None:
    url = f"{sw.base}{sw.main.id}/timeline/"
    s1 = await _get(client, url, sw.tw.manager, thread=str(sw.subs["s1"].id))
    assert len(_rows(s1)) == 2 and all("update_issue" in r for r in _rows(s1))
    main = await _get(client, url, sw.tw.manager, thread="main")
    assert len(_rows(main)) == 1 and "list_issues" in _rows(main)[0]
    unassigned = await _get(client, url, sw.tw.manager, thread="unassigned")
    assert len(_rows(unassigned)) == 1 and "whoami" in _rows(unassigned)[0]
    # The full page takes the same filter.
    page = await _get(client, f"{sw.base}{sw.main.id}/", sw.tw.manager, thread=str(sw.subs["s2"].id))
    assert len(_rows(page)) == 2


async def test_the_chosen_subagent_chip_is_marked(client: AsyncClient, sw: StepsWorld) -> None:
    s1 = str(sw.subs["s1"].id)
    html = await _get(client, f"{sw.base}{sw.main.id}/timeline/", sw.tw.manager, thread=s1)
    chip = html.split(f'data-thread="{s1}"')[0].rsplit("<a ", 1)[1]
    assert "sp-as-thread-option--on" in chip and 'aria-current="true"' in chip
    all_chip = html.split('data-thread="all"')[0].rsplit("<a ", 1)[1]
    assert "aria-current" not in all_chip


async def test_page_lists_and_stored_counts_agree(client: AsyncClient, sw: StepsWorld) -> None:
    """For a reader who sees every issue, each thread's list on the page holds as many steps as it stores."""
    url = f"{sw.base}{sw.main.id}/timeline/"
    for thread, row in sw.subs.items():
        html = await _get(client, url, sw.tw.manager, thread=str(row.id))
        assert len(_rows(html)) == row.step_count, thread
    main = len(_rows(await _get(client, url, sw.tw.manager, thread="main")))
    unassigned = len(_rows(await _get(client, url, sw.tw.manager, thread="unassigned")))
    assert main + unassigned == sw.main.step_count


async def test_a_subagent_page_lists_its_own_steps(client: AsyncClient, sw: StepsWorld) -> None:
    html = await _get(client, f"{sw.base}{sw.subs['s1'].id}/", sw.tw.manager)
    assert 'data-testid="as-steps-subagent-note"' in html
    assert "Steps are assigned to the thread that was active at that moment." in html
    assert 'data-testid="as-thread-filter"' not in html
    assert len(_rows(html)) == 2 and all("update_issue" in r for r in _rows(html))
    # Its own partial is fixed to its thread, whatever the filter asks.
    partial = await _get(client, f"{sw.base}{sw.subs['s1'].id}/timeline/", sw.tw.manager, thread="main")
    assert len(_rows(partial)) == 2


async def test_the_list_counts_steps_of_each_subagent(client: AsyncClient, sw: StepsWorld) -> None:
    html = await _get(client, sw.base, sw.tw.manager)
    cells = [c.split(">", 1)[1].split("<")[0] for c in html.split('data-testid="as-child-steps"')[1:]]
    # s1: two updates; s2: the comment and the private issue; s3's whoami names no issue (on no link).
    assert sorted(cells) == ["0", "2", "2"]


async def test_a_reader_sees_neither_hidden_issues_nor_hidden_threads(client: AsyncClient, sw: StepsWorld) -> None:
    html = await _get(client, f"{sw.base}{sw.main.id}/", sw.tw.lead)
    assert sw.tw.secret.display_key not in html and "show_issue" not in html
    assert "otter-secret" not in html and f'data-thread="{sw.subs["s3"].id}"' not in html
    # s3's whoami is shown, but not as s3's.
    assert sorted(_kinds(html)) == sorted(["main", "subagent", "subagent", "subagent", "unassigned", "unassigned"])
    list_html = await _get(client, sw.base, sw.tw.lead)
    cells = [c.split(">", 1)[1].split("<")[0] for c in list_html.split('data-testid="as-child-steps"')[1:]]
    assert sorted(cells) == ["1", "2"]  # s2's step on the private issue is not counted; s3 is not listed


async def test_a_parent_without_a_visible_subagent_names_no_thread(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    from tests.integration.agent_tree_world import client_session, thread_id

    tw = await build_tree_world(db_session, "ASU", issues=2)
    key, _raw = await ApiKeyService().create_key(session=db_session, user_id=tw.agent.id, name="asu-key")
    built = await client_session(
        db_session, tw, "asu-1", main_issues=[tw.issues[0]], subagents=[(thread_id(1), tw.secret)]
    )
    window = AgentSession(
        api_key_id=key.id,
        user_id=tw.agent.id,
        client_type="mcp",
        client_name="claude-code",
        external_session_id="asu-1",
        started_at=utcnow() - timedelta(hours=1),
        last_activity_at=utcnow(),
    )
    db_session.add(window)
    await db_session.flush()
    db_session.add(
        bounded_log(
            {
                "event_type": "resource_access",
                "user_id": tw.agent.id,
                "project_id": None,
                "agent_session_id": window.id,
                "details": {"tool": "whoami", "source": "mcp"},
                "created_at": utcnow() - timedelta(minutes=5, seconds=30),
            }
        )
    )
    await AgentWorkSessionService().rebuild(db_session, tw.agent.id, "asu-1")
    await db_session.commit()
    html = await _get(client, f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/", tw.lead)
    assert "whoami" in html
    assert 'data-testid="as-thread-filter"' not in html and 'data-thread-kind="' not in html
    assert "could not be assigned to a subagent" not in html
    # A hand-typed filter does not apply where no filter is shown.
    url = f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/timeline/"
    assert "whoami" in await _get(client, url, tw.lead, thread="main")


async def test_a_session_without_a_timeline_says_so(client: AsyncClient, db_session: AsyncSession) -> None:
    from tests.integration.agent_session_world import build_session_world

    w = await build_session_world(db_session, "ASN")
    html = await _get(client, f"/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/", w.manager)
    assert "All steps of the connection are shown here. Subagents were not reported." in html
    assert 'data-testid="as-thread-filter"' not in html


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def test_rest_events_name_the_session_each_step_is_assigned_to(client: AsyncClient, sw: StepsWorld) -> None:
    url = f"/api/v1{sw.base}{sw.main.id}/events/"
    data = await _api(client, url, sw.tw.manager)
    assert data["total_count"] == 7
    by_tool: dict[str, list[tuple[int, str]]] = {}
    for item in data["items"]:
        by_tool.setdefault(item["details"]["tool"], []).append((item["assigned_to"], item["assigned_by"]))
    s1, s2, s3 = (sw.subs[t].id for t in ("s1", "s2", "s3"))
    assert by_tool["update_issue"] == [(s1, "thread_time")] * 2
    assert by_tool["add_comment"] == [(s2, "thread_time")]
    assert by_tool["list_issues"] == [(sw.main.id, "thread_time")]
    assert sorted(by_tool["whoami"]) == sorted([(s3, "thread_time"), (sw.main.id, "connection")])

    unassigned = await _api(client, url, sw.tw.manager, thread="unassigned")
    assert [i["details"]["tool"] for i in unassigned["items"]] == ["whoami"]
    only_s2 = await _api(client, url, sw.tw.manager, thread=str(s2))
    assert {i["details"]["tool"] for i in only_s2["items"]} == {"add_comment", "show_issue"}
    sub = await _api(client, f"/api/v1{sw.base}{s1}/events/", sw.tw.manager)
    assert sub["total_count"] == 2 and {i["assigned_to"] for i in sub["items"]} == {s1}


async def test_rest_events_hide_threads_the_caller_cannot_see(client: AsyncClient, sw: StepsWorld) -> None:
    data = await _api(client, f"/api/v1{sw.base}{sw.main.id}/events/", sw.tw.lead)
    assert data["total_count"] == 6
    s3 = sw.subs["s3"].id
    assert all(item["assigned_to"] != s3 for item in data["items"])
    assert sw.tw.secret.display_key not in str(data)


# ---------------------------------------------------------------------------
# API key project limit
# ---------------------------------------------------------------------------


async def test_a_project_free_step_naming_an_issue_outside_the_keys_projects_is_left_out(
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld
) -> None:
    db_session.add(
        bounded_log(
            {
                "event_type": "resource_access",
                "user_id": sw.tw.agent.id,
                "project_id": None,
                "agent_session_id": sw.window.id,
                "details": {"tool": "whoami", "source": "mcp", "note": sw.tw.q_issue.display_key},
                "created_at": sw.now - timedelta(minutes=11),
            }
        )
    )
    _key, limited = await ApiKeyService().create_key(
        db_session, user_id=sw.tw.agent.id, name="ast-limited", scopes={"projects": [sw.tw.p.key]}
    )
    await db_session.commit()
    url = f"/api/v1{sw.base}{sw.main.id}/events/"
    key = sw.tw.q_issue.display_key

    full = await client.get(url, headers={"Authorization": f"Bearer {sw.raw_key}"})
    assert full.status_code == 200 and key in full.text  # the account sees Q's issue

    narrow = await client.get(url, headers={"Authorization": f"Bearer {limited}"})
    assert narrow.status_code == 200 and key not in narrow.text
    assert narrow.json()["total_count"] == full.json()["total_count"] - 1

    detail = await client.get(f"/api/v1{sw.base}{sw.main.id}/", headers={"Authorization": f"Bearer {limited}"})
    assert detail.status_code == 200
    assert detail.json()["tool_call_count"] == full.json()["total_count"] - 1

    tab = await client.get(
        f"/api/v1/issues/{sw.tw.issues[0].display_key}/agent-sessions/", headers={"Authorization": f"Bearer {limited}"}
    )
    assert tab.status_code == 200 and key not in tab.text


# ---------------------------------------------------------------------------
# A window shared by two client sessions
# ---------------------------------------------------------------------------


async def test_a_shared_window_gives_a_session_only_its_steps_within_its_span(
    db_session: AsyncSession, sw: StepsWorld
) -> None:
    span = (sw.now - timedelta(minutes=36), sw.now - timedelta(minutes=34))
    rows, total = await read_step_rows(db_session, StepWindows(shared=(sw.window.id,), span=span))
    assert total == 3 and {r.at for r in rows} == {sw.now - timedelta(minutes=35)}
    edge = (sw.now - timedelta(minutes=35, seconds=-5), sw.now - timedelta(minutes=30))
    rows, total = await read_step_rows(db_session, StepWindows(shared=(sw.window.id,), span=edge))
    assert total == 3  # 5 s of slack before the span
    rows, total = await read_step_rows(db_session, StepWindows(shared=(sw.window.id,), span=None))
    assert total == 0


async def test_steps_naming_a_wiki_page_the_reader_may_not_read_are_left_out(
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld
) -> None:
    """The lead manages P but may not read its wiki: the page's read and attachment steps are not shown to it."""
    db_session.add(EnabledModule(project_id=sw.tw.p.id, name="wiki"))
    for tool, details in (
        ("read_wiki", {"project_key": sw.tw.p.key, "slug": "zebra-payroll", "title": "Payroll"}),
        ("attach_file", {"container_type": "WikiPage", "container_id": 7, "filename": "zebra-payroll.pdf"}),
    ):
        event = "wiki_read" if tool == "read_wiki" else "attachment_uploaded"
        db_session.add(
            bounded_log(
                {
                    "event_type": event,
                    "user_id": sw.tw.agent.id,
                    "project_id": sw.tw.p.id,
                    "agent_session_id": sw.window.id,
                    "details": {"tool": tool, "source": "mcp", **details},
                    "created_at": sw.now - timedelta(minutes=56),
                }
            )
        )
    await db_session.commit()
    clear_role_cache(db_session)
    url = f"{sw.base}{sw.main.id}/timeline/"

    shown = await _get(client, url, sw.tw.manager, thread="main")
    assert "read_wiki" in shown and "attach_file" in shown  # positive control: the manager reads P's wiki
    hidden = await _get(client, url, sw.tw.lead, thread="main")
    assert "read_wiki" not in hidden and "attach_file" not in hidden and "list_issues" in hidden
    events = await _api(client, f"/api/v1{sw.base}{sw.main.id}/events/", sw.tw.lead)
    assert not {"read_wiki", "attach_file"} & {item["details"].get("tool") for item in events["items"]}


async def test_steps_in_a_restricted_meeting_are_neither_listed_nor_counted(
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld
) -> None:
    """The lead manages P and reads its meetings, but is no participant of one: only the other one's step shows."""
    project, author = sw.tw.p, sw.tw.manager
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    lead_role = await db_session.scalar(select(Role).where(Role.name == f"{sw.tw.prefix} Lead"))
    lead_role.permissions = [*lead_role.permissions, "view_meetings"]
    await db_session.commit()
    clear_role_cache(db_session)
    session = f"{sw.base}{sw.main.id}/"

    async def _totals(user: User) -> tuple[int, int]:
        events = await _api(client, f"/api/v1{session}events/", user)
        return events["total_count"], (await _api(client, f"/api/v1{session}", user))["tool_call_count"]

    before = {user.id: await _totals(user) for user in (sw.tw.lead, author)}
    for number, visibility in ((41, "project"), (42, "participants")):
        talk = await conversations.create(
            db_session, kind=conversations.KIND_MEETING, project_id=project.id, number=number, author_id=author.id
        )
        db_session.add(
            MeetingFactory.build(
                project_id=project.id,
                number=number,
                author_id=author.id,
                conversation_id=talk.id,
                visibility=visibility,
            )
        )
        db_session.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": sw.tw.agent.id,
                    "project_id": project.id,
                    "agent_session_id": sw.window.id,
                    "details": {"tool": "show_meeting", "source": "mcp", "ref": f"meeting:{project.key}/{number}"},
                    "created_at": sw.now - timedelta(minutes=56),
                }
            )
        )
    await db_session.commit()
    clear_role_cache(db_session)

    for user, added in ((sw.tw.lead, 1), (author, 2)):
        listed, counted = before[user.id]
        assert await _totals(user) == (listed + added, counted + added)
        for page in (f"{session}timeline/", session):
            html = await _get(client, page, user, thread="main")
            assert (f"meeting:{project.key}/42" in html) <= (user is author), page
        events = await _api(client, f"/api/v1{session}events/", user)
        refs = {item["details"].get("ref") for item in events["items"]} - {None}
        assert (f"meeting:{project.key}/42" in refs) == (user is author)
        assert f"meeting:{project.key}/41" in refs


async def test_a_typed_query_shows_to_the_agents_person_and_administrators_only(
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld
) -> None:
    """Both manage P; the agent worked for ``manager`` when it asked. ``lead`` sees that it asked, not what."""
    admin = UserFactory.build(login="ast_admin", status="active", is_admin=True)
    db_session.add(admin)
    typed = "who runs the otter merger"
    for details in ({"query": typed, "on_behalf_of": sw.tw.manager.id}, {"query": "an older question"}):
        db_session.add(
            bounded_log(
                {
                    "event_type": "search_query",
                    "user_id": sw.tw.agent.id,
                    "project_id": sw.tw.p.id,
                    "agent_session_id": sw.window.id,
                    "details": {"tool": "who_knows", "source": "mcp", **details},
                    "created_at": sw.now - timedelta(minutes=56),
                }
            )
        )
    await db_session.commit()
    session = f"{sw.base}{sw.main.id}/"
    # A row that does not say whom the agent worked for keeps its text for administrators.
    seen = {sw.tw.lead: set(), sw.tw.manager: {typed}, admin: {typed, "an older question"}}
    for user, queries in seen.items():
        events = await _api(client, f"/api/v1{session}events/", user)
        asked = [item["details"] for item in events["items"] if item["details"].get("tool") == "who_knows"]
        assert len(asked) == 2, user.login  # the step itself stays
        assert {details["query"] for details in asked if "query" in details} == queries, user.login
        for page in (f"{session}timeline/", session):
            html = await _get(client, page, user, thread="main")
            assert "who_knows" in html
            assert {text for text in (typed, "an older question") if text in html} == queries, user.login


async def test_the_stored_step_count_of_an_issue_takes_in_a_step_that_also_names_a_closed_meeting(
    db_session: AsyncSession, sw: StepsWorld
) -> None:
    """The limit named in ``audit_hidden_conversations``: one count for all readers, by the issue alone."""

    async def _count() -> int:
        await AgentWorkSessionService().rebuild(db_session, sw.tw.agent.id, EXTERNAL)
        await db_session.commit()
        return int(
            await db_session.scalar(
                select(func.sum(AgentWorkSessionIssue.step_count))
                .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionIssue.work_session_id)
                .where(
                    AgentWorkSession.external_session_id == EXTERNAL,
                    AgentWorkSessionIssue.issue_id == sw.tw.issues[0].id,
                )
            )
            or 0
        )

    before = await _count()
    for details in (
        {"issue_ref": sw.tw.issues[0].display_key, "ref": f"meeting:{sw.tw.p.key}/42"},
        {"ref": f"meeting:{sw.tw.p.key}/42"},  # names no issue: on no link
    ):
        db_session.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": sw.tw.agent.id,
                    "project_id": sw.tw.p.id,
                    "agent_session_id": sw.window.id,
                    "details": {"tool": "link_passage", "source": "mcp", **details},
                    "created_at": sw.now - timedelta(minutes=44),
                }
            )
        )
    await db_session.commit()
    assert await _count() == before + 1
