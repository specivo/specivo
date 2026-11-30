"""Measured agent time in the AI spend reports: sum and wall clock per row, the totals' own union.

The world of the spend report tests with the prefix ``ra`` (projects ``RAA``
and ``RAB``; ``RAA-1`` public, ``RAA-2`` private) and a second public issue
``RAA-3`` in release ``1.0``. The fixture's measured entries, half-open spans
in hours of the day (UTC):

=====  =======  ======  ============  ===========  =====================
who    issue    model   tool          day          spans
=====  =======  ======  ============  ===========  =====================
alice  RAA-1    m1      claude-code   2026-03-05   09:00-10:00
bob    RAA-3    m1      claude-code   2026-03-05   09:30-10:30
alice  RAA-3    m2      codex         2026-03-06   11:00-11:30
bob    RAA-1    m1      claude-code   2026-03-05   (not measured)
=====  =======  ======  ============  ===========  =====================

Every grouping's row wall clocks add up to more than the totals' wall clock
(2 h: 09:00-10:30 on the 5th and 11:00-11:30 on the 6th), which is the union.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.ai_usage_tools import _report_text
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.ai_spend_report_service import (
    HIDDEN_ISSUE,
    ReportFilters,
    ReportRow,
    SpendReport,
    fold_rows,
    report_csv,
)
from tests.factories.issue import IssueFactory
from tests.services.test_ai_spend_reports import World, build_world, by, entry, run

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

DAY = date(2026, 3, 5)
NEXT = date(2026, 3, 6)
HOUR = 3600


def at(day: date, hour: float) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(hours=hour)


async def measured(
    db: AsyncSession,
    w: World,
    user: User,
    issue: Issue | None,
    spans: list[tuple[float, float]],
    *,
    day: date = DAY,
    model: str = "m1",
    tool: str = "claude-code",
    version: int = 1,
) -> AiUsageEntry:
    row = await entry(db, user, project=w.p, day=day, api="1", issue=issue, model=model, tool=tool)
    row.active_spans = [Range(at(day, a), at(day, b), bounds="[)") for a, b in spans]
    row.active_seconds = int(sum((b - a) * HOUR for a, b in spans))
    row.active_time_version = version
    row.external_session_id = f"{user.login}-{model}"
    await db.flush()
    return row


@dataclass
class Fixture:
    w: World
    other: Issue
    release: Version


@pytest_asyncio.fixture
async def f(db_session: AsyncSession) -> Fixture:
    db = db_session
    w = await build_world(db, "ra")
    release = Version(project_id=w.p.id, name="1.0")
    db.add(release)
    await db.flush()
    pub = w.public_issue
    other = IssueFactory.build(
        project_id=w.p.id,
        project_key=w.p.key,
        tracker_id=pub.tracker_id,
        status_id=pub.status_id,
        priority_id=pub.priority_id,
        author_id=pub.author_id,
        sequence_number=3,
        subject="Other work",
        fixed_version_id=release.id,
    )
    db.add(other)
    await db.flush()
    await measured(db, w, w.alice, pub, [(9, 10)])
    await measured(db, w, w.bob, other, [(9.5, 10.5)])
    await measured(db, w, w.alice, other, [(11, 11.5)], day=NEXT, model="m2", tool="codex")
    await entry(db, w.bob, project=w.p, day=DAY, api="1", issue=pub, model="m1")
    await db.commit()
    return Fixture(w=w, other=other, release=release)


def _time(row: ReportRow) -> tuple[int, int | None, int]:
    return row.active_seconds, row.wall_seconds, row.measured_entries


def _assert_union_total(report: SpendReport, *, overlap: bool = True) -> None:
    """The totals: summed agent time adds up, the wall clock is the union (less than the rows' walls added
    when rows overlap in time)."""
    assert _time(report.totals) == (int(2.5 * HOUR), 2 * HOUR, 3)
    assert report.totals.entries == 4
    assert sum(r.active_seconds for r in report.rows) == report.totals.active_seconds
    walls = sum(r.wall_seconds or 0 for r in report.rows)
    assert walls > 2 * HOUR if overlap else walls == 2 * HOUR
    assert report.agent_time_versions == (1,)


# ---------------------------------------------------------------------------
# Each grouping: per row sum and union, totals the union of everything
# ---------------------------------------------------------------------------


async def test_by_user(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["user"])
    assert _time(by(report, user=w.alice.id)) == (int(1.5 * HOUR), int(1.5 * HOUR), 2)
    bob = by(report, user=w.bob.id)
    assert _time(bob) == (HOUR, HOUR, 1)
    assert bob.entries == 2  # one entry is not measured: unknown, not zero
    assert (bob.agent_hours, bob.wall_hours) == (Decimal("1.00"), Decimal("1.00"))
    _assert_union_total(report)
    assert report.agent_time_shown


async def test_by_issue(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["issue"])
    assert _time(by(report, issue=w.public_issue.id)) == (HOUR, HOUR, 1)
    # bob 09:30-10:30 and alice 11:00-11:30 on the next day: no overlap.
    assert _time(by(report, issue=f.other.id)) == (int(1.5 * HOUR), int(1.5 * HOUR), 2)
    _assert_union_total(report)


async def test_by_model_and_tool(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["model"])
    m1 = by(report, model="m1")
    assert _time(m1) == (2 * HOUR, int(1.5 * HOUR), 2)  # 09:00-10:30, the overlap once
    assert m1.wall_hours == Decimal("1.50") and m1.agent_hours == Decimal("2.00")
    assert _time(by(report, model="m2")) == (HOUR // 2, HOUR // 2, 1)
    _assert_union_total(report, overlap=False)  # the two models never ran at the same time

    report = await run(db_session, w.mgr, w.p, group_by=["tool", "model"])
    assert _time(by(report, tool="claude-code", model="m1")) == (2 * HOUR, int(1.5 * HOUR), 2)
    assert _time(by(report, tool="codex", model="m2")) == (HOUR // 2, HOUR // 2, 1)
    _assert_union_total(report, overlap=False)


async def test_by_version(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["version"])
    assert _time(by(report, version=f.release.id)) == (int(1.5 * HOUR), int(1.5 * HOUR), 2)
    assert _time(by(report, version=None)) == (HOUR, HOUR, 1)
    _assert_union_total(report)
    # A release filter: the time of its issues only.
    one = await run(db_session, w.mgr, w.p, group_by=[], filters=ReportFilters(version_id=f.release.id))
    assert _time(one.totals) == (int(1.5 * HOUR), int(1.5 * HOUR), 2)


async def test_by_period(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["user"], period="day")
    alice = [r for r in report.rows if r.key["user"] == w.alice.id]
    assert {r.period: _time(r) for r in alice} == {DAY: (HOUR, HOUR, 1), NEXT: (HOUR // 2, HOUR // 2, 1)}
    _assert_union_total(report)
    weekly = await run(db_session, w.mgr, w.p, group_by=[], period="week")
    assert [(r.period, _time(r)) for r in weekly.rows] == [(date(2026, 3, 2), (int(2.5 * HOUR), 2 * HOUR, 3))]
    monthly = await run(db_session, w.mgr, w.p, group_by=["model"], period="month")
    assert _time(by(monthly, model="m1")) == (2 * HOUR, int(1.5 * HOUR), 2)


async def test_without_grouping_the_one_row_is_the_total(db_session: AsyncSession, f: Fixture) -> None:
    report = await run(db_session, f.w.mgr, f.w.p, group_by=[])
    assert len(report.rows) == 1
    assert _time(report.rows[0]) == _time(report.totals) == (int(2.5 * HOUR), 2 * HOUR, 3)


async def test_payer_totals_have_their_own_union(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    db = db_session
    row = await measured(db, w, w.bob, w.public_issue, [(9, 10)])
    row.payer = "employer"
    await db.commit()
    report = await run(db, w.mgr, w.p, group_by=["user"])
    payers = {r.key["payer"]: r for r in report.payer_totals}
    assert _time(payers["employer"]) == (HOUR, HOUR, 1)
    assert _time(payers["unknown"]) == (int(2.5 * HOUR), 2 * HOUR, 3)
    assert report.totals.wall_seconds == 2 * HOUR  # 09:00-10:30 and 11:00-11:30, bob's new hour inside


# ---------------------------------------------------------------------------
# Folding, seat rows, nothing measured
# ---------------------------------------------------------------------------


async def test_folded_rows_add_agent_time_but_have_no_wall_clock(db_session: AsyncSession, f: Fixture) -> None:
    report = await run(db_session, f.w.mgr, f.w.p, group_by=["user"])
    folded = fold_rows(report.rows, report.currency, report.seat_cost_shown)
    assert folded.active_seconds == int(2.5 * HOUR) and folded.measured_entries == 3
    assert folded.wall_seconds is None and folded.wall_hours is None
    assert folded.agent_hours == Decimal("2.50")


async def test_seat_only_rows_have_no_time(db_session: AsyncSession, f: Fixture) -> None:
    report = await run(db_session, f.w.admin, group_by=["user", "model"])
    seat = [r for r in report.rows if r.seat_only]
    assert seat and all(_time(r) == (0, 0, 0) and r.agent_hours is None for r in seat)
    _assert_union_total(report)


async def test_nothing_measured(db_session: AsyncSession) -> None:
    w = await build_world(db_session, "rn")
    await entry(db_session, w.alice, project=w.p, day=DAY, api="1")
    await db_session.commit()
    report = await run(db_session, w.mgr, w.p, group_by=["user"])
    assert not report.agent_time_shown and report.agent_time_versions == ()
    row = report.rows[0]
    assert (row.agent_hours, row.wall_hours, row.measured_entries, row.entries) == (None, None, 0, 1)
    lines = list(csv.DictReader(io.StringIO(report_csv(report))))
    assert lines[0]["agent_hours"] == "" and lines[0]["wall_hours"] == ""
    assert lines[-1]["period"] == "total" and lines[-1]["agent_hours"] == ""
    text = _report_text(report, w.p, None, False)
    assert "agent_time=" not in text and "wall=" not in text


async def test_internal_callers_can_skip_agent_time(db_session: AsyncSession, f: Fixture) -> None:
    report = await run(db_session, f.w.mgr, f.w.p, group_by=["user"], with_agent_time=False)
    assert not report.agent_time_shown
    assert all(r.measured_entries == 0 for r in report.rows)


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


async def test_own_visibility_counts_own_time_only(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.alice, w.p, group_by=["issue"])
    assert _time(report.totals) == (int(1.5 * HOUR), int(1.5 * HOUR), 2)
    assert {r.key["issue"] for r in report.rows} == {w.public_issue.id, f.other.id}
    assert _time(by(report, issue=f.other.id)) == (HOUR // 2, HOUR // 2, 1)  # never bob's hour


async def test_hidden_issues_leave_the_totals_and_fold_into_one_hidden_row(
    db_session: AsyncSession, f: Fixture
) -> None:
    w = f.w
    db = db_session
    # bob works on the private issue 12:00-13:00; carol (every entry, but not private issues) never sees it.
    await measured(db, w, w.bob, w.private_issue, [(12, 13)])
    await db.commit()
    carol = await run(db, w.carol, w.p, group_by=["issue"])
    assert _time(carol.totals) == (int(2.5 * HOUR), 2 * HOUR, 3)
    assert HIDDEN_ISSUE not in {r.key["issue"] for r in carol.rows}
    mgr = await run(db, w.mgr, w.p, group_by=["issue"])
    assert _time(mgr.totals) == (int(3.5 * HOUR), 3 * HOUR, 4)

    # carol's own entries on two private issues she cannot see: one hidden row whose wall clock is their union.
    pub = w.public_issue
    second = IssueFactory.build(
        project_id=w.p.id,
        project_key=w.p.key,
        tracker_id=pub.tracker_id,
        status_id=pub.status_id,
        priority_id=pub.priority_id,
        author_id=w.mgr.id,
        sequence_number=4,
        subject="Private two",
        is_private=True,
    )
    db.add(second)
    await db.flush()
    await measured(db, w, w.carol, w.private_issue, [(14, 15)])
    await measured(db, w, w.carol, second, [(14.5, 15.5)])
    await db.commit()
    carol = await run(db, w.carol, w.p, group_by=["issue"])
    hidden = by(carol, issue=HIDDEN_ISSUE)
    assert _time(hidden) == (2 * HOUR, int(1.5 * HOUR), 2)
    assert _time(carol.totals) == (int(4.5 * HOUR), int(3.5 * HOUR), 5)


# ---------------------------------------------------------------------------
# Outputs: CSV and the MCP text
# ---------------------------------------------------------------------------


async def test_csv_columns(db_session: AsyncSession, f: Fixture) -> None:
    report = await run(db_session, f.w.mgr, f.w.p, group_by=["model"])
    lines = list(csv.DictReader(io.StringIO(report_csv(report))))
    m1 = next(r for r in lines if r["model"] == "m1")
    assert (m1["agent_hours"], m1["wall_hours"]) == ("2.00", "1.50")
    total = lines[-1]
    assert total["period"] == "total"
    assert (total["agent_hours"], total["wall_hours"]) == ("2.50", "2.00")


async def test_mcp_text(db_session: AsyncSession, f: Fixture) -> None:
    w = f.w
    report = await run(db_session, w.mgr, w.p, group_by=["user"])
    text = _report_text(report, w.p, None, False)
    assert "user=Rep Alice: entries=2 tokens=2200 agent_time=1.50h wall=1.50h marginal=" in text
    assert "user=Rep Bob: entries=2 tokens=2200 agent_time=1.00h wall=1.00h measured=1/2 marginal=" in text
    assert "Total: entries=4 tokens=4400 agent_time=2.50h wall=2.00h measured=3/4 marginal=" in text
    assert "rows' wall clocks do not add up" in text
