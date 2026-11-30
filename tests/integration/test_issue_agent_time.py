"""Measured agent time on the issue page: the Time tab block, the AI usage tab numbers, REST and MCP.

The world of the spend report tests with its own prefix (projects ``IATA`` and
``IATB``; ``IATA-1`` public, ``IATA-2`` private): the manager sees every
entry, alice and bob only their own, carol every entry but those of private
issues (and no time entries), plus eve, who reads issues and time entries but
not AI usage.
"""

from __future__ import annotations

import html as html_lib
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.time_entry import TimeEntryActivity
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.time_entry import TimeEntryFactory
from tests.factories.user import UserFactory
from tests.services.test_ai_spend_reports import World, _member, _role, build_world, entry

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BLOCK = "/partials/issues/{key}/agent-time/"
USAGE_TAB = "/partials/issues/{key}/ai-usage/"
PAGE = "/issue/{key}/"
API = "/api/v1/issues/{key}/agent-time/"
DAY = date(2026, 3, 5)


def at(hour: float) -> datetime:
    return datetime(2026, 3, 5, tzinfo=UTC) + timedelta(hours=hour)


async def measured(
    db: AsyncSession,
    w: World,
    user: User,
    issue: Issue,
    spans: list[tuple[float, float]],
    *,
    session: str = "s1",
    version: int = 1,
) -> AiUsageEntry:
    row = await entry(db, user, project=w.p, day=DAY, api="1", issue=issue)
    row.active_spans = [Range(at(a), at(b), bounds="[)") for a, b in spans]
    row.active_seconds = int(sum((b - a) * 3600 for a, b in spans))
    row.active_time_version = version
    row.external_session_id = session
    await db.flush()
    return row


async def child(db: AsyncSession, parent: Issue, number: int, *, private: bool = False) -> Issue:
    issue = IssueFactory.build(
        project_id=parent.project_id,
        project_key=parent.project_key,
        tracker_id=parent.tracker_id,
        status_id=parent.status_id,
        priority_id=parent.priority_id,
        author_id=parent.author_id,
        sequence_number=number,
        subject=f"Child {number}",
        parent_id=parent.id,
        is_private=private,
    )
    db.add(issue)
    await db.flush()
    return issue


async def logged(db: AsyncSession, w: World, issue: Issue, hours: str) -> None:
    """An agent-logged time entry (source ``mcp``) by the manager."""
    activity = TimeEntryActivity(name=f"iat work {issue.id} {hours}", position=901, active=True)
    db.add(activity)
    await db.flush()
    db.add(
        TimeEntryFactory.build(
            project_id=w.p.id,
            issue_id=issue.id,
            user_id=w.mgr.id,
            activity_id=activity.id,
            hours=Decimal(hours),
            spent_on=DAY,
            source="mcp",
        )
    )
    await db.flush()


async def build_agent_world(db_session: AsyncSession) -> World:
    """The world above (eve included)."""
    world = await build_world(db_session, "iat")
    eve = UserFactory.build(login="iat_eve", status="active", display_name="Rep Eve")
    db_session.add(eve)
    await db_session.flush()
    role = await _role(db_session, "iat Time reader", ["view_issues", "view_time_entries"], "all")
    await _member(db_session, world.p, eve, role)
    world.users["eve"] = eve
    await db_session.commit()
    clear_role_cache(db_session)
    return world


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_agent_world(db_session)


def _cookies(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _get(client: AsyncClient, user: User, url: str, **params: str) -> tuple[int, str]:
    resp = await client.get(url, params=params, cookies=_cookies(user), follow_redirects=False)
    return resp.status_code, resp.text


async def _block(client: AsyncClient, user: User, key: str = "IATA-1", **params: str) -> str:
    status, html = await _get(client, user, BLOCK.format(key=key), **params)
    assert status == 200, html[:500]
    return html


def _testid(html: str, testid: str) -> str:
    match = re.search(rf'data-testid="{testid}"[^>]*>(.*?)</(span|p|div|a|dd|strong)>', html, re.S)
    assert match, testid
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", "", match.group(1))).split())


# ---------------------------------------------------------------------------
# The Time tab block
# ---------------------------------------------------------------------------


async def test_block_shows_wall_clock_agent_time_and_sessions(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a")
    await measured(db, w, w.bob, w.public_issue, [(9.5, 10.75)], session="b")
    await db.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-wall") == "1 h 45 min"
    assert _testid(html, "agent-time-sum") == "2 h 15 min"
    assert _testid(html, "agent-time-sessions") == "2"
    assert "Agent time (measured)" in html
    # Wall clock comes first.
    assert html.index('data-testid="agent-time-wall"') < html.index('data-testid="agent-time-sum"')
    for absent in ("agent-time-partly", "agent-time-versions", "agent-time-partial-view", "agent-time-estimate"):
        assert f'data-testid="{absent}"' not in html
    assert 'href="#ai-usage"' in html
    # Without sub-issues there is no switch.
    assert 'data-testid="agent-time-scope"' not in html


async def test_block_without_measured_time_says_so(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-empty").startswith("No agent time measured yet.")
    assert 'data-testid="agent-time-guide"' in html
    assert 'data-testid="agent-time-wall"' not in html

    await entry(db_session, w.alice, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await db_session.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-empty").startswith("Not measured: 1 usage entry has no measured time.")
    assert "0 min" not in html


async def test_block_notes_partly_measured_versions_and_partial_view(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a", version=1)
    await measured(db, w, w.bob, w.public_issue, [(11, 12)], session="b", version=2)
    await entry(db, w.bob, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await db.commit()
    html = await _block(client, w.mgr)
    assert "1 usage entry has no measured time" in _testid(html, "agent-time-partly")
    assert "(1, 2)" in _testid(html, "agent-time-versions")
    assert 'data-testid="agent-time-partial-view"' not in html
    # Alice sees only her own entry: one hour, "of the usage you can see".
    html = await _block(client, w.alice)
    assert _testid(html, "agent-time-wall") == "1 h"
    assert _testid(html, "agent-time-partial-view") == "Of the usage you can see."


async def test_block_follows_the_sub_issue_switch(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    db = db_session
    sub = await child(db, w.public_issue, 3)
    hidden = await child(db, w.public_issue, 4, private=True)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    await measured(db, w, w.bob, sub, [(9.5, 11)], session="s")
    await measured(db, w, w.bob, hidden, [(13, 17)], session="h")
    await db.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-wall") == "6 h"
    assert 'data-testid="agent-time-scope"' in html
    assert 'aria-current="true" data-testid="agent-time-sub-on"' in html
    assert "/partials/issues/IATA-1/agent-time/?sub=0" in html
    assert "/issue/IATA-1/ai-usage/?sub=0" in html  # works without JavaScript

    html = await _block(client, w.mgr, sub="0")
    assert _testid(html, "agent-time-wall") == "1 h"
    assert 'aria-current="true" data-testid="agent-time-sub-off"' in html
    # Carol cannot see the private sub-issue: its time is not in her roll-up.
    html = await _block(client, w.carol)
    assert _testid(html, "agent-time-wall") == "2 h"
    assert _testid(html, "agent-time-sum") == "2 h 30 min"
    # ... and nothing hints that the hidden sub-issue has usage.
    assert 'data-testid="agent-time-partial-view"' not in html


async def test_estimate_line(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    db = db_session
    await logged(db, w, w.public_issue, "2.50")
    await db.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-estimate-hours") == "2 h 30 min"
    assert _testid(html, "agent-time-estimate-state") == "counted, no measured time"
    # Carol may not read time entries: no estimate line for her.
    assert 'data-testid="agent-time-estimate"' not in await _block(client, w.carol)

    await measured(db, w, w.alice, w.public_issue, [(9, 10)])
    await db.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-estimate-state") == "not counted, measured time exists"
    assert _testid(html, "agent-time-sum") == "1 h"

    sub = await child(db, w.public_issue, 3)
    await logged(db, w, sub, "1.00")
    await db.commit()
    html = await _block(client, w.mgr)
    assert _testid(html, "agent-time-estimate-hours") == "3 h 30 min"
    assert _testid(html, "agent-time-estimate-state") == "1 h counted, on issues without measured time"


async def test_block_gate(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    # Eve reads time entries but not AI usage; dave is no member; carol cannot see the private issue.
    assert (await _get(client, w.eve, BLOCK.format(key="IATA-1")))[0] == 404
    assert (await _get(client, w.dave, BLOCK.format(key="IATA-1")))[0] == 404
    assert (await _get(client, w.carol, BLOCK.format(key="IATA-2")))[0] == 404
    assert (await _get(client, w.mgr, BLOCK.format(key="IATA-2")))[0] == 200
    resp = await client.get(BLOCK.format(key="IATA-1"), follow_redirects=False)
    assert resp.status_code in (302, 303, 307)


async def test_issue_page_time_tab_per_permission(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    # Eve: the tab with its entries, without the block.
    status, html = await _get(client, w.eve, PAGE.format(key="IATA-1"))
    assert status == 200
    assert 'data-tab="time"' in html and 'data-testid="time-tab-entries"' in html
    assert 'data-testid="time-tab-agent-time"' not in html
    # Carol: AI usage without time entries; the tab holds only the block.
    status, html = await _get(client, w.carol, PAGE.format(key="IATA-1"))
    assert status == 200
    assert 'data-tab="time"' in html and 'data-testid="time-tab-agent-time"' in html
    assert 'data-testid="time-tab-entries"' not in html
    # The manager: both, the block above the entries.
    status, html = await _get(client, w.mgr, PAGE.format(key="IATA-1"))
    assert html.index('data-testid="time-tab-agent-time"') < html.index('data-testid="time-tab-entries"')


# ---------------------------------------------------------------------------
# The AI usage tab
# ---------------------------------------------------------------------------


async def test_ai_usage_tab_shows_the_two_numbers_and_follows_the_switch(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    db = db_session
    sub = await child(db, w.public_issue, 3)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    await measured(db, w, w.bob, sub, [(9.5, 11)], session="s")
    await db.commit()
    status, html = await _get(client, w.mgr, USAGE_TAB.format(key="IATA-1"))
    assert status == 200
    assert _testid(html, "aiu-issue-wall") == "2 h"
    assert _testid(html, "aiu-issue-agent-sum") == "2 h 30 min"
    status, html = await _get(client, w.mgr, USAGE_TAB.format(key="IATA-1"), sub="0")
    assert _testid(html, "aiu-issue-wall") == "1 h"
    assert _testid(html, "aiu-issue-agent-sum") == "1 h"


async def test_ai_usage_tab_without_measured_time_says_not_measured(
    client: AsyncClient, db_session: AsyncSession, w: World
) -> None:
    await entry(db_session, w.alice, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await db_session.commit()
    status, html = await _get(client, w.mgr, USAGE_TAB.format(key="IATA-1"))
    assert status == 200
    assert _testid(html, "aiu-issue-wall") == "Not measured"
    assert _testid(html, "aiu-issue-agent-sum") == "Not measured"


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def test_rest_read(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    db = db_session
    sub = await child(db, w.public_issue, 3)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    await measured(db, w, w.bob, sub, [(9.5, 11)], session="s", version=2)
    await entry(db, w.bob, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await logged(db, w, w.public_issue, "2.00")
    await db.commit()
    resp = await client.get(API.format(key="IATA-1"), headers=_bearer(w.mgr))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "issue": "IATA-1",
        "include_subissues": True,
        "wall_seconds": 7200,
        "active_seconds": 9000,
        "measured_entries": 2,
        "unmeasured_entries": 1,
        "versions": [1, 2],
        "sessions": 2,
        "partial_view": False,
        "estimate_hours": 2.0,
        "estimate_counted_hours": 0.0,
        "estimate_counted": False,
    }
    only = (
        await client.get(API.format(key="IATA-1"), params={"include_subissues": "false"}, headers=_bearer(w.mgr))
    ).json()
    assert (only["wall_seconds"], only["include_subissues"], only["measured_entries"]) == (3600, False, 1)


async def test_rest_read_permissions(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.private_issue, [(9, 10)])
    await measured(db, w, w.alice, w.public_issue, [(9, 10)])
    await db.commit()
    assert (await client.get(API.format(key="IATA-2"), headers=_bearer(w.carol))).status_code == 404
    assert (await client.get(API.format(key="IATA-1"), headers=_bearer(w.dave))).status_code in (403, 404)
    # Eve may see the issue but not AI usage, and has no entries: zeros.
    eve = (await client.get(API.format(key="IATA-1"), headers=_bearer(w.eve))).json()
    assert (eve["wall_seconds"], eve["measured_entries"], eve["unmeasured_entries"]) == (0, 0, 0)
    assert eve["partial_view"] is False  # does not tell that others' entries exist
    alice = (await client.get(API.format(key="IATA-1"), headers=_bearer(w.alice))).json()
    assert alice["wall_seconds"] == 3600


async def test_rest_read_hides_a_private_sub_issue(client: AsyncClient, db_session: AsyncSession, w: World) -> None:
    db = db_session
    hidden = await child(db, w.public_issue, 3, private=True)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    await measured(db, w, w.bob, hidden, [(12, 14)], session="h")
    await db.commit()
    carol = (await client.get(API.format(key="IATA-1"), headers=_bearer(w.carol))).json()
    assert (carol["wall_seconds"], carol["active_seconds"], carol["measured_entries"]) == (3600, 3600, 1)
    assert carol["sessions"] == 1
    assert carol["partial_view"] is False
    mgr = (await client.get(API.format(key="IATA-1"), headers=_bearer(w.mgr))).json()
    assert (mgr["wall_seconds"], mgr["measured_entries"]) == (3 * 3600, 2)
