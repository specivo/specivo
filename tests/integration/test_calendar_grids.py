"""The calendar pages' month and week views (``?view=month``, ``?view=week``).

The world is :mod:`tests.integration.calendar_world`, "now" fixed at
2026-12-02T18:00Z: 3 December for Alex (Bangkok), 2 December for Priya (UTC).
Both write English, whose weeks start on Sunday (en-US). Items are checked by
the cell they are in (``data-date``), not only by being on the page.
"""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from tests.integration.calendar_html import (
    POPOVER_HEADERS,
    Node,
    bar_refs,
    bars,
    busy_days,
    cells,
    day_list,
    grid_templates,
    heads,
    item_refs,
    parse,
)
from tests.integration.calendar_world import (  # noqa: F401
    HIDDEN_PRED,
    SECRET,
    SECRET_PATTERN,
    CalendarWorld,
    build_calendar_world,
    dated,
    dec,
    frozen_now,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

HX = {"HX-Request": "true", "HX-Target": "sp-calendar"}


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "CGR")


def project_url(cw: CalendarWorld, query: str = "") -> str:
    return f"/projects/{cw.home.key}/calendar/" + (f"?{query}" if query else "")


async def get(client: AsyncClient, user: User, url: str, headers: dict[str, str] | None = None) -> Response:
    cookies = {"access_token": _make_access_token(user, get_settings())}
    return await client.get(url, cookies=cookies, headers=headers or {}, follow_redirects=False)


def _testid_links(html: str) -> dict[str, str]:
    """The href of each link with a ``data-testid``."""
    links = (n for n in parse(html).iter() if n.tag == "a" and "data-testid" in n.attrs)
    return {n.attrs["data-testid"]: n.attrs["href"] for n in links}


async def page(client: AsyncClient, user: User, url: str) -> str:
    resp = await get(client, user, url)
    assert resp.status_code == 200, (resp.status_code, resp.headers.get("location"))
    return resp.text


async def popover(client: AsyncClient, user: User, cw: CalendarWorld, day: str, view: str = "month") -> Node:
    """The list the day popover ("+N more") loads for *day*: the same URL with the day, answered alone."""
    return await popover_at(client, user, project_url(cw, f"view={view}&date={day}"), day)


async def popover_at(client: AsyncClient, user: User, href: str, day: str) -> Node:
    """The list the popover loads from a "+N more" link's *href* (as the page's script does: without its hash)."""
    resp = await get(client, user, href.split("#")[0], POPOVER_HEADERS)
    assert resp.status_code == 200, resp.status_code
    listed = day_list(resp.text, day)
    assert listed is not None, day
    return listed


async def day_refs(client: AsyncClient, user: User, cw: CalendarWorld, day: str) -> list[str]:
    """The refs of every item on *day* in a month (its popover's list), not only the lanes shown."""
    return item_refs(await popover(client, user, cw, day))


async def days_listing(client: AsyncClient, user: User, cw: CalendarWorld, html: str, ref: str) -> list[str]:
    """The days of the month page *html* whose list holds *ref*."""
    return [day for day in sorted(busy_days(html)) if ref in await day_refs(client, user, cw, day)]


# ---------------------------------------------------------------------------
# Month
# ---------------------------------------------------------------------------


async def test_month_puts_each_item_on_its_day(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-01"))
    grid = cells(html)
    # Sunday weeks (English): 29 Nov to 2 Jan, five rows.
    assert sorted(grid)[0] == "2026-11-29" and sorted(grid)[-1] == "2027-01-02" and len(grid) == 35
    assert cw.key("late_for_version") in bar_refs(grid["2026-12-05"])
    assert cw.key("late_for_version") not in await day_refs(client, cw.alex, cw, "2026-12-04")
    # 5 to 8 Dec, a span: on each of its days (in the lanes or behind "+N more"), not before or after.
    assert await days_listing(client, cw.alex, cw, html, cw.key("successor")) == [f"2026-12-0{n}" for n in range(5, 9)]
    first = await popover(client, cw.alex, cw, "2026-12-01")
    assert "version" in [n.attrs["data-kind"] for n in first.find_all(data_testid="cal-item")]
    # The leading days of November hold their items too (the month boundary).
    assert "sprint" in [bar.attrs["data-kind"] for bar in bars(grid["2026-11-30"])]
    # Days of the months around are dimmed, today (3 Dec in Bangkok) is marked.
    assert grid["2026-11-29"].has_class("sp-cal-cell-out") and not grid["2026-12-01"].has_class("sp-cal-cell-out")
    assert grid["2026-12-03"].has_class("sp-cal-cell-today")
    assert parse(html).find_all(data_testid="cal-range")[0].all_text() == "December 2026"


async def test_a_sprint_is_one_bar_per_week_row(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    db_session.add(
        Sprint(project_id=cw.home.id, name="Sprint 13", status="planned", start_date=dec(1), end_date=dec(14))
    )
    await db_session.commit()
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-10&kinds=sprint"))
    sprint_heads = [
        (day, span)
        for day, cell in cells(html).items()
        for bar in bars(cell)
        if "data-head" in bar.attrs and "Sprint 13" in bar.all_text()
        for span in [next(c for c in bar.attrs["class"].split() if c.startswith("sp-cal-span-"))]
    ]
    # Rows 29 Nov-5 Dec, 6-12 Dec and 13-19 Dec: three bars, the middle one a whole week.
    assert sorted(sprint_heads) == [
        ("2026-12-01", "sp-cal-span-5"),
        ("2026-12-06", "sp-cal-span-7"),
        ("2026-12-13", "sp-cal-span-2"),
    ]
    grid = cells(html)
    on_days = [day for day, cell in grid.items() if any("Sprint 13" in b.all_text() for b in bars(cell))]
    assert on_days == [date(2026, 12, d).isoformat() for d in range(1, 15)]


async def test_an_issue_span_replaces_its_start_and_due_items(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-01"))
    span = cw.key("span")  # 4 to 9 Dec
    assert heads(html, span) == [("2026-12-04", "sp-cal-span-2"), ("2026-12-06", "sp-cal-span-4")]
    kinds = {
        bar.attrs["data-kind"]
        for cell in cells(html).values()
        for bar in bars(cell)
        if bar.attrs.get("data-ref") == span
    }
    assert kinds == {"issue_span"}
    # With due dates only, the issue is a due item on 9 Dec and nothing else.
    due_only = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-01&kinds=issue_due"))
    assert [day for day, cell in cells(due_only).items() if span in bar_refs(cell)] == ["2026-12-09"]


async def test_a_busy_day_shows_three_and_more(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    for n in range(5):
        await dated(db_session, cw, f"Busy item {n}", None, dec(16), assignee=cw.alex)
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-01"))
    busy = cells(html)["2026-12-16"]
    assert busy.attrs["data-count"] == "5"
    assert len(bars(busy)) == 3
    more = busy.find_all(data_testid="cal-more-link")
    assert len(more) == 1 and more[0].all_text().startswith("+2 more")
    assert more[0].attrs["href"] == project_url(cw, "view=month&date=2026-12-16")
    # The cell is named by its day link: the date and the count.
    number = busy.find_all(id="sp-cal-n-2026-12-16")
    assert busy.attrs["aria-labelledby"] == "sp-cal-n-2026-12-16"
    assert len(number) == 1 and number[0].attrs["aria-label"] == "Wed, December 16, 2026, 5 items"
    # The page carries no copy of the day's list; the popover loads it, all five.
    assert not grid_templates(html) and "data-sp-cal-daylist" not in html
    assert len(item_refs(await popover_at(client, cw.alex, more[0].attrs["href"], "2026-12-16"))) == 5


async def test_the_selected_day_is_listed_under_the_grid(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-05"))
    tree = parse(html)
    daylist = tree.find_all(data_testid="cal-daylist")
    assert len(daylist) == 1 and daylist[0].attrs["data-date"] == "2026-12-05"
    assert cw.key("late_for_version") in item_refs(daylist[0])
    selected = cells(html)["2026-12-05"]
    assert selected.attrs["tabindex"] == "0" and selected.attrs.get("aria-selected") == "true"
    others = [cell for day, cell in cells(html).items() if day != "2026-12-05"]
    assert all(cell.attrs["tabindex"] == "-1" and cell.attrs["aria-selected"] == "false" for cell in others)
    # Without a date, today is selected (3 Dec in Bangkok).
    today = parse(await page(client, cw.alex, project_url(cw, "view=month"))).find_all(data_testid="cal-daylist")
    assert today[0].attrs["data-date"] == "2026-12-03"


async def test_month_pager_moves_by_month(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-17&kinds=sprint"))
    links = {
        n.attrs["data-testid"]: n.attrs["href"] for n in parse(html).iter() if n.tag == "a" and "data-testid" in n.attrs
    }
    base = project_url(cw)
    assert links["cal-prev"] == f"{base}?view=month&date=2026-11-01&kinds=sprint"
    assert links["cal-next"] == f"{base}?view=month&date=2027-01-01&kinds=sprint"
    assert links["cal-today"] == f"{base}?view=month&kinds=sprint"
    assert "cal-more" not in links


async def test_overdue_issues_fold_above_the_grid(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=month"))
    fold = parse(html).find_all(data_testid="cal-overdue-fold")
    assert len(fold) == 1 and fold[0].tag == "details"
    assert cw.key("long_overdue") in item_refs(fold[0])


# ---------------------------------------------------------------------------
# Week start
# ---------------------------------------------------------------------------


async def test_weeks_start_by_language_and_preference(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    async def first_cells() -> tuple[str, str]:
        month = sorted(cells(await page(client, cw.alex, project_url(cw, "view=month&date=2026-12-10"))))[0]
        week = sorted(cells(await page(client, cw.alex, project_url(cw, "view=week&date=2026-12-10"))))[0]
        return month, week

    assert await first_cells() == ("2026-11-29", "2026-12-06")  # en: Sunday
    await db_session.execute(update(User).where(User.id == cw.alex.id).values(language="fr"))
    await db_session.commit()
    assert await first_cells() == ("2026-11-30", "2026-12-07")  # fr: Monday
    await db_session.execute(
        update(User).where(User.id == cw.alex.id).values(preferences={"calendar_week_start": "sunday"})
    )
    await db_session.commit()
    assert await first_cells() == ("2026-11-29", "2026-12-06")  # the preference wins
    await db_session.execute(
        update(User).where(User.id == cw.alex.id).values(language="en", preferences={"calendar_week_start": "monday"})
    )
    await db_session.commit()
    assert await first_cells() == ("2026-11-30", "2026-12-07")


async def test_the_week_start_is_saved_from_preferences(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    alex = cw.alex
    cookies = {"access_token": _make_access_token(alex, get_settings())}
    form = await client.get("/my/preferences/", cookies=cookies)
    assert 'name="calendar_week_start"' in form.text and 'value="auto" selected' in form.text
    csrf = next(
        value.split("=", 1)[1].split(";")[0]
        for key, value in form.headers.multi_items()
        if key.lower() == "set-cookie" and value.startswith("csrf_token=")
    )

    async def post(data: dict[str, str]) -> None:
        resp = await client.post(
            "/my/preferences/",
            data={**data, "csrf_token": csrf},
            cookies={**cookies, "csrf_token": csrf},
            headers={"x-csrf-token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        await db_session.refresh(alex)

    await post({"calendar_week_start": "saturday", "timezone": "Asia/Bangkok"})
    assert alex.preferences.get("calendar_week_start") == "saturday"
    await post({"language": "en"})  # a form without the field leaves the week start alone
    assert alex.preferences.get("calendar_week_start") == "saturday"
    await post({"calendar_week_start": "friday"})  # not a choice: unchanged
    assert alex.preferences.get("calendar_week_start") == "saturday"
    await post({"calendar_week_start": "auto"})
    assert "calendar_week_start" not in alex.preferences


# ---------------------------------------------------------------------------
# Time zones
# ---------------------------------------------------------------------------


async def test_all_day_items_land_on_the_same_date_in_bangkok_and_utc(client: AsyncClient, cw: CalendarWorld) -> None:
    query = "view=month&date=2026-12-01"
    alex_html = await page(client, cw.alex, project_url(cw, query))
    priya_html = await page(client, cw.priya, project_url(cw, query))
    alex, priya = cells(alex_html), cells(priya_html)
    for key, day in (
        ("late_for_sprint", "2026-12-06"),
        ("due_dec_2", "2026-12-02"),
        ("late_for_version", "2026-12-05"),
    ):
        ref = cw.key(key)
        assert await days_listing(client, cw.alex, cw, alex_html, ref) == [day]
        assert await days_listing(client, cw.priya, cw, priya_html, ref) == [day]
    # Today differs: 3 Dec in Bangkok, 2 Dec in UTC.
    assert alex["2026-12-03"].has_class("sp-cal-cell-today") and priya["2026-12-02"].has_class("sp-cal-cell-today")


async def test_a_month_across_a_clock_change(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    # Clocks go back in Paris on 25 Oct 2026; the month's window still covers whole days.
    await db_session.execute(update(User).where(User.id == cw.alex.id).values(timezone="Europe/Paris"))
    await db_session.commit()
    first = await dated(db_session, cw, "Before the change", None, date(2026, 10, 24), assignee=cw.alex)
    on_day = await dated(db_session, cw, "On the change", None, date(2026, 10, 25), assignee=cw.alex)
    lead = await dated(db_session, cw, "First of the grid", None, date(2026, 9, 27), assignee=cw.alex)
    html = await page(client, cw.alex, project_url(cw, "view=month&date=2026-10-15&kinds=issue_due"))
    grid = cells(html)
    # Sunday weeks: from 27 Sep (the leading days of September) to Saturday 31 Oct, five rows.
    assert sorted(grid)[0] == "2026-09-27" and sorted(grid)[-1] == "2026-10-31"
    assert bar_refs(grid["2026-10-24"]) == [first.display_key]
    assert bar_refs(grid["2026-10-25"]) == [on_day.display_key]
    assert bar_refs(grid["2026-09-27"]) == [lead.display_key]


# ---------------------------------------------------------------------------
# Week
# ---------------------------------------------------------------------------


async def test_week_lays_out_seven_days_and_a_day_pager(client: AsyncClient, cw: CalendarWorld) -> None:
    html = await page(client, cw.alex, project_url(cw, "view=week&date=2026-12-03"))
    grid = cells(html)
    assert sorted(grid) == [date(2026, 11, 29 + n).isoformat() for n in range(2)] + [
        date(2026, 12, n).isoformat() for n in range(1, 6)
    ]
    assert heads(html, cw.key("span")) == [("2026-12-04", "sp-cal-span-2")]
    assert cw.key("late_for_version") in bar_refs(grid["2026-12-05"])
    assert "sprint" in [b.attrs["data-kind"] for b in bars(grid["2026-11-30"])]
    # No timed items yet: no hour grid.
    tree = parse(html)
    assert not tree.find_all(data_testid="cal-hours")
    # The one-day pager (phones) and the selected day's list.
    daylist = tree.find_all(data_testid="cal-daylist")[0]
    assert daylist.attrs["data-date"] == "2026-12-03" and daylist.has_class("sp-cal-dayl-week")
    links = _testid_links(html)
    base = project_url(cw)
    assert links["cal-prev-day"] == f"{base}?view=week&date=2026-12-02"
    assert links["cal-next-day"] == f"{base}?view=week&date=2026-12-04"
    assert links["cal-prev"] == f"{base}?view=week&date=2026-11-26"
    assert links["cal-next"] == f"{base}?view=week&date=2026-12-10"
    # The range heading names the week.
    assert parse(html).find_all(data_testid="cal-range")[0].attrs["data-first"] == "2026-11-29"


# ---------------------------------------------------------------------------
# View switch and URL state
# ---------------------------------------------------------------------------


async def test_the_day_popover_gets_the_day_list_alone(client: AsyncClient, cw: CalendarWorld) -> None:
    for view in ("month", "week"):
        resp = await get(client, cw.alex, project_url(cw, f"view={view}&date=2026-12-05"), POPOVER_HEADERS)
        assert resp.status_code == 200
        tree = parse(resp.text)
        # The day's list and nothing of the page around it; not a navigation, so no URL is pushed.
        assert not tree.find_all(id="sp-calendar") and not tree.find_all(data_testid="cal-cell")
        listed = day_list(resp.text, "2026-12-05")
        assert listed is not None and cw.key("late_for_version") in item_refs(listed)
        assert "HX-Push-Url" not in resp.headers
        assert resp.headers["Cache-Control"] == "private, no-store" and "HX-Target" in resp.headers["Vary"]
    # The agenda has no popover: the header is ignored and the page answers.
    resp = await get(client, cw.alex, project_url(cw, "date=2026-12-05"), POPOVER_HEADERS)
    assert resp.status_code == 200 and parse(resp.text).find_all(id="sp-calendar")


async def test_a_busy_week_day_shows_twelve_lanes_and_more(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    for n in range(14):
        await dated(db_session, cw, f"Busy item {n}", None, dec(16), assignee=cw.alex)
    html = await page(client, cw.alex, project_url(cw, "view=week&date=2026-12-16&kinds=issue_due"))
    busy = cells(html)["2026-12-16"]
    assert busy.attrs["data-count"] == "14" and len(bars(busy)) == 12
    (more,) = busy.find_all(data_testid="cal-more-link")
    assert more.all_text().startswith("+2 more") and more.attrs["aria-haspopup"] == "dialog"
    # Without JavaScript it goes to the day's list, which shows as the link's target.
    assert more.attrs["href"] == project_url(cw, "view=week&date=2026-12-16&kinds=issue_due") + "#sp-cal-dayl"
    assert parse(html).find_all(data_testid="cal-popover")
    assert len(item_refs(await popover_at(client, cw.alex, more.attrs["href"], "2026-12-16"))) == 14


async def test_switching_views_keeps_date_and_filters(client: AsyncClient, cw: CalendarWorld) -> None:
    url = project_url(cw, f"view=month&date=2026-12-17&kinds=sprint&assignee={cw.alex.login}")
    resp = await get(client, cw.priya, url, HX)
    assert resp.status_code == 200 and resp.headers["HX-Push-Url"] == url
    views = parse(resp.text).find_all(data_testid="cal-views")[0]
    hrefs = {a.attrs["data-view"]: a.attrs["href"] for a in views.iter() if a.tag == "a"}
    base = project_url(cw)
    assert hrefs["agenda"] == f"{base}?date=2026-12-17&kinds=sprint&assignee={cw.alex.login}"
    assert hrefs["week"] == f"{base}?view=week&date=2026-12-17&kinds=sprint&assignee={cw.alex.login}"
    assert hrefs["month"] == url
    assert 'aria-current="page" data-view="month"' in resp.text
    # The filter form carries the view and the date.
    assert '<input type="hidden" name="view" value="month">' in resp.text
    assert '<input type="hidden" name="date" value="2026-12-17">' in resp.text


async def test_agenda_days_are_dropped_from_grid_urls(client: AsyncClient, cw: CalendarWorld) -> None:
    resp = await get(client, cw.alex, project_url(cw, "view=month&days=28"))
    assert resp.status_code == 303 and resp.headers["location"] == project_url(cw, "view=month")
    agenda = await page(client, cw.alex, project_url(cw, "days=28"))
    views = parse(agenda).find_all(data_testid="cal-views")[0]
    assert {a.attrs["data-view"]: a.attrs["href"] for a in views.iter() if a.tag == "a"}["month"] == project_url(
        cw, "view=month"
    )


async def test_the_summary_counts_the_grids_busy_days(client: AsyncClient, cw: CalendarWorld) -> None:
    html = (await get(client, cw.alex, project_url(cw, "view=week&date=2026-12-03"), HX)).text
    tree = parse(html)
    summary = next(n for n in tree.iter() if "data-sp-cal-summary" in n.attrs).all_text()
    busy = sum(1 for cell in cells(html).values() if cell.attrs["data-count"] != "0")
    assert summary.startswith(f"{busy} days with items")


# ---------------------------------------------------------------------------
# Visibility and escaping
# ---------------------------------------------------------------------------


async def test_private_items_stay_out_of_cells_counts_and_more(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    # Three more of Alex's on 4 Dec, so the day overflows: the private one must not count for Priya.
    for n in range(3):
        await dated(db_session, cw, f"Visible chore {n}", None, dec(4), assignee=cw.alex)
    for query in (
        "view=month&date=2026-12-04",
        "view=week&date=2026-12-04",
        "view=month&date=2026-12-01&kinds=issue_due",
    ):
        html = await page(client, cw.priya, project_url(cw, query))
        for secret in (SECRET, cw.key("private"), HIDDEN_PRED, SECRET_PATTERN):
            assert secret not in html, (query, secret)
    month = "view=month&date=2026-12-04"
    alex_day = cells(await page(client, cw.alex, project_url(cw, month)))["2026-12-04"]
    priya_html = await page(client, cw.priya, project_url(cw, month))
    priya_day = cells(priya_html)["2026-12-04"]
    assert int(alex_day.attrs["data-count"]) == int(priya_day.attrs["data-count"]) + 1
    priya_more = priya_day.find_all(data_testid="cal-more-link")[0].all_text()
    alex_more = alex_day.find_all(data_testid="cal-more-link")[0].all_text()
    assert int(alex_more.split()[0].lstrip("+")) == int(priya_more.split()[0].lstrip("+")) + 1
    listed = await popover(client, cw.priya, cw, "2026-12-04")
    assert cw.key("private") not in item_refs(listed)
    assert len(item_refs(listed)) == int(priya_day.attrs["data-count"])


async def test_bar_titles_are_escaped(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    await dated(db_session, cw, '<img src=x onerror="alert(1)">', dec(8), dec(10), assignee=cw.alex)
    for query in ("view=month&date=2026-12-08", "view=week&date=2026-12-08"):
        html = await page(client, cw.alex, project_url(cw, query))
        assert "<img src=x" not in html and "&lt;img src=x" in html
        assert 'title="Scheduled: ' in html
