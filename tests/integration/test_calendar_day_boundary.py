"""The day boundary: at 2026-12-02T18:30Z it is 3 December in Bangkok and still 2 December in UTC.

A change made at that instant moves two issues: X to 3 December and Y to 2 December. Each reader's "today" is
their own: X is today's item in Bangkok and tomorrow's in UTC, Y is today's in UTC and already overdue in
Bangkok. The all-day dates themselves do not move: X is on 3 December and Y on 2 December on every surface for
both readers. A weekly pattern planned in Bangkok at 06:00 (23:00Z the evening before) stays on its Monday in
the pattern's zone for the UTC reader too.

Surfaces read: the agenda over REST (default window), the project calendar (agenda, month and week), the
timeline endpoint, the ICS feed.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration import scenario_surfaces as surf
from tests.integration.calendar_html import Node, parse
from tests.integration.scenario_support import (  # noqa: F401
    no_ai,
    preview_and_apply,
    scenario_factory,
)
from tests.integration.scenario_world import Scenario, dec, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def boundary(scenario_factory, db_session: AsyncSession, client: AsyncClient):  # noqa: F811
    """The scenario plus X and Y, moved by a change applied at the frozen 18:30Z."""
    sc: Scenario = await scenario_factory("DBY")
    sc.add("x", await issue(db_session, sc, "Order the banners", None, dec(20), assignee=sc.alex))
    sc.add("y", await issue(db_session, sc, "Collect the keys", None, dec(21), assignee=sc.priya))
    await preview_and_apply(client, db_session, sc.alex, sc, "x", due="2026-12-03")
    await preview_and_apply(client, db_session, sc.alex, sc, "y", due="2026-12-02")
    return sc


def _classes(node: Node) -> list[str]:
    return node.attrs.get("class", "").split()


async def _default_agenda(client: AsyncClient, user, sc: Scenario) -> dict:
    resp = await client.get("/api/v1/agenda/", params={"scope": f"project:{sc.home.key}"}, headers=surf.bearer(user))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _days_of(body: dict, ref: str) -> list[str]:
    return [i["date"] for i in body["items"] if i["ref"] == ref]


async def test_the_default_agenda_starts_on_each_readers_own_today(client: AsyncClient, boundary: Scenario) -> None:
    sc = boundary
    bangkok = await _default_agenda(client, sc.alex, sc)
    utc = await _default_agenda(client, sc.priya, sc)

    assert (bangkok["window"]["today"], bangkok["window"]["timezone"]) == ("2026-12-03", "Asia/Bangkok")
    assert (utc["window"]["today"], utc["window"]["timezone"]) == ("2026-12-02", "UTC")
    # X: due 3 December on the same calendar date for both; today's item in Bangkok, the next day's in UTC.
    assert _days_of(bangkok, sc.key("x")) == _days_of(utc, sc.key("x")) == ["2026-12-03"]
    assert min(i["date"] for i in bangkok["items"]) >= "2026-12-03"
    # Y: due 2 December for both; overdue in Bangkok (it is 3 December there), still due today in UTC.
    assert _days_of(bangkok, sc.key("y")) == []
    assert sc.key("y") in [i["ref"] for i in bangkok["overdue"]]
    assert _days_of(utc, sc.key("y")) == ["2026-12-02"]
    assert sc.key("y") not in [i["ref"] for i in utc["overdue"]]
    # "Overdue" is a marker of the reader's today, not of the stored date.
    y_bangkok = next(i for i in bangkok["overdue"] if i["ref"] == sc.key("y"))
    assert y_bangkok["start"] == "2026-12-02"  # `date` is where the agenda lists it (clamped to the window start)
    assert "overdue" in {m["code"] for m in y_bangkok["markers"]}
    y_utc = next(i for i in utc["items"] if i["ref"] == sc.key("y"))
    assert "overdue" not in {m["code"] for m in y_utc["markers"]}


async def test_the_agenda_page_marks_today_per_reader(client: AsyncClient, boundary: Scenario) -> None:
    sc = boundary
    html = {
        "alex": await surf.page_html(client, sc.alex, surf.project_calendar_url(sc)),
        "priya": await surf.page_html(client, sc.priya, surf.project_calendar_url(sc)),
    }
    days = {
        who: {n.attrs["data-day"]: n for n in parse(page).find_all(data_testid="cal-day")} for who, page in html.items()
    }
    today = {"alex": "2026-12-03", "priya": "2026-12-02"}
    for who in ("alex", "priya"):
        marked = [day for day, node in days[who].items() if "sp-cal-day-today" in _classes(node)]
        assert marked == [today[who]], (who, marked)
        # X is in the 3 December section for both readers: the same calendar date.
        refs = [n.attrs.get("data-ref") for n in days[who]["2026-12-03"].find_all(data_testid="cal-item")]
        assert sc.key("x") in refs, who
    # Bangkok's page starts on 3 December: 2 December is not on it.
    assert "2026-12-02" not in days["alex"]
    # Y: overdue for Bangkok (in the Overdue group), a today item for UTC.
    (group,) = parse(html["alex"]).find_all(data_testid="cal-overdue")
    assert sc.key("y") in [n.attrs.get("data-ref") for n in group.find_all(data_testid="cal-item")]
    (utc_group,) = parse(html["priya"]).find_all(data_testid="cal-overdue")  # A and B are overdue for everyone
    assert sc.key("y") not in [n.attrs.get("data-ref") for n in utc_group.find_all(data_testid="cal-item")]
    y_refs = [n.attrs.get("data-ref") for n in days["priya"]["2026-12-02"].find_all(data_testid="cal-item")]
    assert sc.key("y") in y_refs


async def test_the_month_and_week_mark_the_readers_today_cell(client: AsyncClient, boundary: Scenario) -> None:
    sc = boundary
    for view in ("month", "week"):
        for user, today in ((sc.alex, "2026-12-03"), (sc.priya, "2026-12-02")):
            html = await surf.page_html(client, user, surf.project_calendar_url(sc), view=view, date="2026-12-02")
            cells = parse(html).find_all(data_testid="cal-cell")
            marked = [c.attrs["data-date"] for c in cells if "sp-cal-cell-today" in _classes(c)]
            assert marked == [today], (view, user.login, marked)


async def test_the_timeline_says_the_same_today(client: AsyncClient, boundary: Scenario) -> None:
    sc = boundary
    bangkok = await surf.timeline_json(client, sc.alex, sc)
    utc = await surf.timeline_json(client, sc.priya, sc)
    assert bangkok["window"]["today"] == "2026-12-03"
    assert utc["window"]["today"] == "2026-12-02"
    # The bars' dates are the same calendar dates for both.
    for body in (bangkok, utc):
        rows = {r["ref"]: r for r in body["rows"]}
        assert rows[sc.key("x")]["due"] == "2026-12-03"
        assert rows[sc.key("y")]["due"] == "2026-12-02"
    marks = {r["ref"]: {m["code"] for m in r["markers"]} for r in bangkok["rows"]}
    assert "overdue" in marks[sc.key("y")]
    assert "overdue" not in {m["code"] for r in utc["rows"] if r["ref"] == sc.key("y") for m in r["markers"]}


async def test_the_feed_keeps_all_day_dates_for_both_readers(
    client: AsyncClient, db_session: AsyncSession, boundary: Scenario
) -> None:
    sc = boundary
    for user in (sc.alex, sc.priya):
        seen = await surf.ics(db_session, client, user, sc)
        assert seen["x"][1] == dec(3), user.login
        assert seen["y"][1] == dec(2), user.login


async def test_a_bangkok_morning_pattern_stays_on_its_monday_for_the_utc_reader(
    client: AsyncClient, db_session: AsyncSession, boundary: Scenario
) -> None:
    """06:00 Monday in Bangkok is 23:00Z on Sunday: the item is Monday's, in the pattern's zone, for every reader."""
    sc = boundary
    for user in (sc.alex, sc.priya):
        body = await surf.agenda_json(client, user, sc, kinds="recurring")
        days = [date.fromisoformat(i["date"]) for i in body["items"] if i["kind"] == "recurring"]
        assert days, user.login
        assert {d.weekday() for d in days} == {0}, (user.login, days)
        assert {i["timezone"] for i in body["items"] if i["kind"] == "recurring"} == {"Asia/Bangkok"}
        feed = await surf.feed_calendar(db_session, client, user, sc, "due")
        events = [e for e in feed.walk("VEVENT") if "Weekly report" in str(e.get("summary"))]
        assert events, user.login
        for event in events:  # every occurrence stays on its Monday: all-day, so no zone can move it
            day = event.decoded("dtstart")
            assert isinstance(day, date) and not isinstance(day, datetime) and day.weekday() == 0, (user.login, day)
