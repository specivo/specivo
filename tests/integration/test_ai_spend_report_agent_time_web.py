"""Measured agent time on the report surfaces: REST (JSON and CSV), the report pages, the MCP tool, the dashboard.

The world of the spend report tests with the prefix ``rh`` (projects ``RHA``
and ``RHB``). Measured entries (half-open spans, UTC): alice on ``RHA-1``
09:00-10:00 and bob on ``RHA-3`` 09:30-10:30 on 2026-03-05, plus an entry of
bob without measured time. Per person one hour each; together 1.5 h of wall
clock and 2 h of agent time.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient, Response
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.mcp.ai_usage_tools import _ai_usage_report
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.time_entry import TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.user import ServiceAccountFactory
from tests.services.test_ai_spend_reports import World, build_world, entry

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DAY = date(2026, 3, 5)
MARCH = {"from_date": "2026-03-01", "to_date": "2026-03-31"}
TODAY = utcnow().date()


async def measured(
    db: AsyncSession, w: World, user: User, issue: Issue | None, start: float, end: float, *, day: date = DAY
) -> AiUsageEntry:
    row = await entry(db, user, project=w.p, day=day, api="1", issue=issue)
    base = datetime(day.year, day.month, day.day, tzinfo=UTC)
    row.active_spans = [Range(base + timedelta(hours=start), base + timedelta(hours=end), bounds="[)")]
    row.active_seconds = int((end - start) * 3600)
    row.active_time_version = 1
    await db.flush()
    return row


async def _issue(db: AsyncSession, w: World, seq: int, **kw: Any) -> Issue:
    pub = w.public_issue
    issue = IssueFactory.build(
        project_id=w.p.id,
        project_key=w.p.key,
        tracker_id=pub.tracker_id,
        status_id=pub.status_id,
        priority_id=pub.priority_id,
        author_id=w.mgr.id,
        sequence_number=seq,
        subject=f"Work {seq}",
        **kw,
    )
    db.add(issue)
    await db.flush()
    return issue


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    db = db_session
    world = await build_world(db, "rh")
    other = await _issue(db, world, 3)
    await measured(db, world, world.alice, world.public_issue, 9, 10)
    await measured(db, world, world.bob, other, 9.5, 10.5)
    await entry(db, world.bob, project=world.p, day=DAY, api="1", issue=world.public_issue)
    await db.commit()
    clear_role_cache(db)
    return world


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, user: User, url: str, **params: str) -> Response:
    resp = await client.get(url, params=params, cookies=_cookies(user), follow_redirects=False)
    assert resp.status_code == 200, resp.text[:500]
    return resp


def _text(resp: Response) -> str:
    return " ".join(resp.text.split())


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def test_rest_rows_and_totals(client: AsyncClient, w: World) -> None:
    body = (await _get(client, w.mgr, "/api/v1/projects/RHA/ai-usage/report/", **MARCH, group_by="user")).json()
    rows = {r["key"]["user"]: r for r in body["rows"]}
    alice, bob = rows[w.alice.id], rows[w.bob.id]
    assert (alice["agent_hours"], alice["wall_hours"], alice["measured_entries"]) == ("1.00", "1.00", 1)
    assert (bob["agent_hours"], bob["wall_hours"], bob["measured_entries"], bob["entries"]) == ("1.00", "1.00", 1, 2)
    totals = body["totals"]
    # The union of 09:00-10:00 and 09:30-10:30, not the rows' two hours.
    assert (totals["agent_hours"], totals["wall_hours"], totals["measured_entries"]) == ("2.00", "1.50", 2)
    assert body["agent_time_versions"] == [1]
    # One payer total (nobody says who paid): it is the whole set, with the same union.
    [unknown] = body["payer_totals"]
    assert unknown["key"]["payer"] == "unknown"
    assert (unknown["agent_hours"], unknown["wall_hours"]) == ("2.00", "1.50")


async def test_rest_instance_report_and_unmeasured_rows(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await entry(db_session, w.alice, project=w.q, day=DAY, api="1", model="lab-model-9")
    await db_session.commit()
    body = (await _get(client, w.admin, "/api/v1/ai-usage/report/", **MARCH, group_by="project")).json()
    rows = {r["key"]["project"]: r for r in body["rows"] if not r["seat_only"]}
    assert rows[w.q.id]["agent_hours"] is None and rows[w.q.id]["wall_hours"] is None
    assert rows[w.q.id]["measured_entries"] == 0 and rows[w.q.id]["entries"] == 1
    assert rows[w.p.id]["wall_hours"] == "1.50"
    assert body["totals"]["wall_hours"] == "1.50"


async def test_rest_own_visibility(client: AsyncClient, w: World) -> None:
    body = (await _get(client, w.alice, "/api/v1/projects/RHA/ai-usage/report/", **MARCH, group_by="")).json()
    assert (body["totals"]["agent_hours"], body["totals"]["wall_hours"]) == ("1.00", "1.00")


async def test_csv(client: AsyncClient, w: World) -> None:
    resp = await _get(client, w.mgr, "/api/v1/projects/RHA/ai-usage/report/", **MARCH, group_by="issue", format="csv")
    lines = list(csv.DictReader(io.StringIO(resp.text)))
    by_issue = {r["issue"]: r for r in lines if r["period"] != "total"}
    assert by_issue[f"{w.p.key}-1"]["agent_hours"] == "1.00"
    assert by_issue[f"{w.p.key}-3"]["wall_hours"] == "1.00"
    assert (lines[-1]["period"], lines[-1]["agent_hours"], lines[-1]["wall_hours"]) == ("total", "2.00", "1.50")


async def test_csv_neutralises_formula_labels_next_to_hours(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    row = await measured(db_session, w, w.alice, None, 12, 13)
    row.git_branch = "=HYPERLINK(1)"
    await db_session.commit()
    resp = await _get(client, w.mgr, "/api/v1/projects/RHA/ai-usage/report/", **MARCH, group_by="branch", format="csv")
    line = next(r for r in csv.DictReader(io.StringIO(resp.text)) if "HYPERLINK" in r["branch"])
    assert line["branch"] == "'=HYPERLINK(1)" and line["agent_hours"] == "1.00"


# ---------------------------------------------------------------------------
# Report pages
# ---------------------------------------------------------------------------


async def test_project_report_page_columns(client: AsyncClient, w: World) -> None:
    html = _text(await _get(client, w.mgr, "/projects/RHA/ai-usage/report/", **MARCH, group="user"))
    assert "Agent hours</th>" in html and "Wall-clock hours</th>" in html
    assert 'data-testid="spend-wall-clock">1 h 30 min<' in html
    assert "Agent time: 2 h" in html and "partly measured" in html
    assert 'data-testid="spend-agent-hours" title="1 of 2 entries measured">1.00<' in html
    total = html.split('class="sp-spend-total-row"', 1)[1]
    assert re.search(r'data-testid="spend-agent-hours"[^>]*>2\.00<', total)
    assert re.search(r'data-testid="spend-wall-hours">1\.50<', total)


async def test_report_page_hides_the_columns_when_nothing_is_measured(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await entry(db_session, w.alice, project=w.q, day=DAY, api="1")
    await db_session.commit()
    html = _text(await _get(client, w.alice, "/projects/RHB/ai-usage/report/", **MARCH, group="user"))
    assert 'data-testid="spend-table"' in html
    assert "Wall-clock hours" not in html and 'data-testid="spend-agent-time"' not in html


async def test_admin_page_shows_the_union(client: AsyncClient, w: World) -> None:
    html = _text(await _get(client, w.admin, "/admin/ai-spend/", **MARCH, group="user"))
    assert 'data-testid="spend-wall-clock">1 h 30 min<' in html


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


async def _mcp(db: AsyncSession, user: User, **kw: Any) -> str:
    args: dict[str, Any] = {
        "project_key": "RHA",
        "date_from": "2026-03-01",
        "date_to": "2026-03-31",
        "preset": None,
        "group_by": "user",
        "period": None,
        "currency": "USD",
        "rate_policy": None,
        "include_seat_cost": False,
        "user_login": None,
        "tool": None,
        "model": None,
        "cost_type": None,
        "sort": "key",
    }
    args.update(kw)
    clear_role_cache(db)
    return await _ai_usage_report(db, user, **args)


async def test_mcp_report(db_session: AsyncSession, w: World) -> None:
    text = await _mcp(db_session, w.mgr)
    assert "user=Rep Alice: entries=1 tokens=1100 agent_time=1.00h wall=1.00h spend=" in text
    assert "user=Rep Bob: entries=2 tokens=2200 agent_time=1.00h wall=1.00h measured=1/2 spend=" in text
    assert text.splitlines()[-1].startswith("Total: entries=3 tokens=3300 agent_time=2.00h wall=1.50h measured=2/3")
    issue = await _mcp(db_session, w.mgr, issue_ref=f"{w.p.key}-1", group_by="")
    assert "Total: entries=2 tokens=2200 agent_time=1.00h wall=1.00h measured=1/2" in issue


async def test_mcp_report_without_measured_time(db_session: AsyncSession, w: World) -> None:
    text = await _mcp(db_session, w.mgr, model="no-such-model")
    assert "agent_time=" not in text


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


def _block(resp: Response) -> str:
    match = re.search(r'<section[^>]*data-testid="dash-spend".*?</section>', _text(resp))
    assert match is not None
    return match.group(0)


async def _time_entry(
    db: AsyncSession, user: User, issue: Issue | None, hours: str, project_id: int, **kw: Any
) -> None:
    activity = TimeEntryActivity(name=f"rh act {user.login} {hours}", position=1)
    db.add(activity)
    await db.flush()
    db.add(
        TimeEntry(
            project_id=project_id,
            issue_id=issue.id if issue else None,
            user_id=user.id,
            activity_id=activity.id,
            hours=Decimal(hours),
            spent_on=TODAY,
            **kw,
        )
    )
    await db.flush()


async def _today_measured(db: AsyncSession, w: World, user: User, issue: Issue | None, hours: float) -> None:
    await measured(db, w, user, issue, 1, 1 + hours, day=TODAY)


async def test_dashboard_measured_only(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    await _today_measured(db_session, w, w.alice, w.public_issue, 1.5)
    await _time_entry(db_session, w.mgr, w.public_issue, "1.0", w.p.id)
    await db_session.commit()
    block = _block(await _get(client, w.admin, "/"))
    assert 'data-testid="dash-spend-agent-hours">1.5 h' in block
    assert 'data-basis="measured"' in block
    assert 'data-testid="dash-spend-people-hours">People: 1.0 h' in block


async def test_dashboard_estimates_only(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    agent = ServiceAccountFactory.build(login="rh-agent", status="active")
    db_session.add(agent)
    await db_session.flush()
    await _time_entry(db_session, agent, w.public_issue, "2.5", w.p.id)
    await _time_entry(db_session, w.mgr, w.public_issue, "0.5", w.p.id, source="mcp")  # agent-logged in a person's name
    await _time_entry(db_session, w.mgr, None, "1.0", w.p.id)
    await db_session.commit()
    block = _block(await _get(client, w.admin, "/"))
    assert 'data-testid="dash-spend-agent-hours">3.0 h' in block
    assert 'data-basis="estimated"' in block
    assert 'data-testid="dash-spend-people-hours">People: 1.0 h' in block  # the MCP entry is not people's


async def test_dashboard_measured_and_estimates_on_different_issues(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    db = db_session
    other = await _issue(db, w, 7)
    agent = ServiceAccountFactory.build(login="rh-agent2", status="active")
    db.add(agent)
    await db.flush()
    await _today_measured(db, w, w.alice, w.public_issue, 1.0)
    await _time_entry(db, agent, w.public_issue, "4.0", w.p.id)  # measured issue: not counted
    await _time_entry(db, agent, other, "2.0", w.p.id)  # nothing measured there: counted
    await _time_entry(db, agent, None, "3.0", w.p.id)  # no issue, but the project has measured time
    await _time_entry(db, agent, None, "0.5", w.q.id)  # no issue, a project without measured time
    await db.commit()
    block = _block(await _get(client, w.admin, "/"))
    assert 'data-testid="dash-spend-agent-hours">3.5 h' in block  # 1.0 + 2.0 + 0.5
    assert 'data-basis="partly_estimated"' in block
    assert 'data-testid="dash-spend-people-hours">People: 0.0 h' in block


async def test_dashboard_manager_counts_only_managed_measured_time(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    """mgr manages RHA only: measured time in RHB is neither shown nor stops RHB's estimates elsewhere."""
    db = db_session
    await _today_measured(db, w, w.alice, w.public_issue, 0.5)
    row = await entry(db, w.bob, project=w.q, day=TODAY, api="1")
    base = datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=UTC)
    row.active_spans = [Range(base + timedelta(hours=5), base + timedelta(hours=9), bounds="[)")]
    row.active_seconds, row.active_time_version = 4 * 3600, 1
    await db.commit()
    block = _block(await _get(client, w.mgr, "/"))
    assert 'data-testid="dash-spend-agent-hours">0.5 h' in block
