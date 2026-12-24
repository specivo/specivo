"""E2E: the project timeline (Gantt) page.

A project with issues of every shape, dated around the server's today (UTC,
the admin's zone): two bars linked by a broken "precedes" relation, a bar
with progress, a milestone (due date only), an open bar (start date only), a
parent with a child, an undated issue, and a title with markup. The chart's
SVG marks carry their kind and key (``ecmeta_sp_mark`` / ``ecmeta_sp_ref``),
so the tests count and measure them against the endpoint's rows.

The pure mapping of ``modules/timeline-layout.js`` (dates to pixels at each
zoom, row layout, dependency points, mark per shape) is tested here too,
through ``window.spTimeline.layout``: the repository has no JavaScript unit
test runner.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import join_as_developer
from tests.e2e.pages.timeline_page import TimelinePage

pytestmark = [pytest.mark.e2e]

#: Page functions: the mark *sel* is drawn at another width / x than *w* / *x* (or, for x, scrolled out).
WIDTH_CHANGED = (
    "([sel, w]) => { const el = document.querySelector(sel);"
    " return el && Math.abs(el.getBoundingClientRect().width - w) > 5; }"
)
X_CHANGED = (
    "([sel, x]) => { const el = document.querySelector(sel);"
    " return !el || Math.abs(el.getBoundingClientRect().x - x) > 3; }"
)
#: Page function: the dataZoom window no longer starts at *start* (ms).
WINDOW_MOVED = (
    "start => { const z = document.querySelector('[data-sp-timeline]');"
    " const c = window.spTimeline.controllers().find((x) => x.el === z);"
    " const w = c && c.state.chart ? c.state.chart.getOption().dataZoom[0].startValue : null;"
    " return w !== null && Math.abs(w - start) > 1000; }"
)
#: Page function: the words the chart uses for the days *start* to *end* (ms, exclusive end) in the live region.
SHOWN = (
    "([a, b]) => { const f = (ms) => spFormatDate(new Date(ms),"
    " {timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric'});"
    " return `Shown: ${f(a)} to ${f(b - 86400000)}`; }"
)
DAY_MS = 86_400_000
XSS_TITLE = '<img src=x onerror="window.__tlXss=1"> Fix <b>the</b> gate'


def _day(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


def _patch(api: httpx.Client, key: str, **fields: object) -> None:
    current = api.get(f"/api/v1/issues/{key}/").json()
    resp = api.patch(f"/api/v1/issues/{key}/", json={**fields, "lock_version": current["lock_version"]})
    assert resp.status_code == 200, resp.text


@pytest.fixture
def world(api_client: httpx.Client) -> dict:
    key = create_project(api_client, "TLN")["key"]
    admin = api_client.get("/api/v1/users/autocomplete/", params={"q": "e2e_admin"}).json()[0]
    join_as_developer(api_client, key, admin["id"])
    version = api_client.post(f"/api/v1/projects/{key}/versions/", json={"name": "1.0", "effective_date": _day(10)})
    assert version.status_code == 201, version.text
    v1 = version.json()["id"]

    def issue(subject: str, **fields: object) -> str:
        return create_issue(api_client, key, subject, **fields)["key"]

    def issue_id(issue_key: str) -> int:
        return api_client.get(f"/api/v1/issues/{issue_key}/").json()["id"]

    made = {
        "found": issue("Lay the foundation", start_date=_day(-3), due_date=_day(2), fixed_version_id=v1, done_ratio=40),
        "walls": issue(
            "Raise the walls", start_date=_day(4), due_date=_day(8), fixed_version_id=v1, assigned_to_id=admin["id"]
        ),
        "launch": issue("Launch day", due_date=_day(12), fixed_version_id=v1),
        "survey": issue("Survey the site", start_date=_day(-5)),
        "xss": issue(XSS_TITLE, start_date=_day(1), due_date=_day(3)),
        "roof": issue("Roof"),
        "loose": issue("Write the FAQ"),
        # A long issue makes the axis longer than a year, so every zoom preset shows a part of it.
        "plan": issue("Plan the next year", start_date=_day(-200), due_date=_day(200)),
    }
    made["tiles"] = issue("Order the tiles", start_date=_day(5), due_date=_day(6), parent_id=issue_id(made["roof"]))
    # "precedes" pushes the successor when it is created; moving the successor back breaks it.
    resp = api_client.post(
        f"/api/v1/issues/{made['found']}/relations/", json={"issue_to_key": made["walls"], "relation_type": "precedes"}
    )
    assert resp.status_code == 201, resp.text
    _patch(api_client, made["walls"], start_date=_day(1), due_date=_day(8))
    data = api_client.get(f"/api/v1/projects/{key}/timeline/").json()
    assert [(d["from"], d["to"], d["violated"]) for d in data["dependencies"]] == [
        (made["found"], made["walls"], True)
    ], data["dependencies"]
    return {"key": key, "issues": made, "api": data}


def test_one_mark_per_row_at_its_dates(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    rows = world["api"]["rows"]
    issues = world["issues"]

    expect(tl.row_marks()).to_have_count(len(rows))
    for row in rows:
        expect(tl.mark_of(row["ref"])).to_have_count(1)
    shapes = {row["ref"]: row["shape"] for row in rows}
    assert shapes[issues["launch"]] == "milestone" and shapes[issues["survey"]] == "open"
    expect(tl.mark("milestone", issues["launch"])).to_have_count(1)
    expect(tl.mark("open", issues["survey"])).to_have_count(1)
    expect(tl.mark("derived", issues["roof"])).to_have_count(1)
    expect(tl.mark("progress", issues["found"])).to_have_count(1)
    # The undated issue is listed as unscheduled, not drawn.
    expect(tl.mark_of(issues["loose"])).to_have_count(0)
    expect(admin_page.get_by_test_id("tl-unscheduled")).to_contain_text("Write the FAQ")

    # Dates: a bar starts where its start day starts and covers its due day; the milestone sits on its day.
    found = tl.box(tl.mark("bar", issues["found"]))
    xss = tl.box(tl.mark("bar", issues["xss"]))
    per_day = (xss["x"] - found["x"]) / 4  # their starts are four days apart (-3, +1)
    assert abs(found["width"] - 6 * per_day) <= 5  # -3 .. +2 inclusive (a bar covers its due day)
    launch = tl.box(tl.mark("milestone", issues["launch"]))
    launch_centre = launch["x"] + launch["width"] / 2
    expected = found["x"] + per_day * (12 - (-3)) + per_day / 2
    assert abs(launch_centre - expected) <= 3, (launch_centre, expected)
    progress = tl.box(tl.mark("progress", issues["found"]))
    assert abs(progress["width"] - 6 * per_day * 0.4) <= 5

    # The table holds the same rows, in the same order.
    assert tl.table_refs() == [row["ref"] for row in rows]
    tracker.assert_no_errors()


def test_dependency_runs_from_end_to_start_and_a_broken_one_is_dashed(admin_page: Page, world: dict) -> None:
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    issues = world["issues"]

    found = tl.box(tl.mark("bar", issues["found"]))
    walls = tl.box(tl.mark("bar", issues["walls"]))
    assert found["x"] < walls["x"]
    line = tl.mark("dep-violated", issues["walls"])
    expect(line).to_have_count(1)
    expect(line).to_have_attribute("stroke-dasharray", re.compile(r"\d"))
    expect(tl.mark("dep", issues["walls"])).to_have_count(0)
    # The line leaves the predecessor's end and ends at the successor's start.
    path = tl.box(line)
    assert abs(path["x"] - (found["x"] + found["width"])) <= 3 or path["x"] <= walls["x"]
    # At risk is a shape too (a hollow triangle after the bar), not colour alone.
    expect(tl.mark("cue-risk", issues["walls"])).to_have_count(1)
    expect(tl.mark("cue-risk", issues["found"])).to_have_count(0)
    # The same fact in words, in the table.
    row = tl.table.locator(f'[data-ref="{issues["walls"]}"]')
    expect(row).to_contain_text(f"Starts before {issues['found']} ends")


def test_zoom_presets_change_the_visible_window_and_today_is_marked(admin_page: Page, world: dict) -> None:
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    drawn = tl.wait_drawn()
    issues = world["issues"]
    expect(tl.canvas.locator("svg text", has_text="Today")).to_have_count(1)
    expect(tl.zoom_link("Weeks")).to_have_attribute("aria-current", "true")

    week = tl.box(tl.mark("bar", issues["found"]))["width"]
    tl.zoom_link("Days").click()
    expect(admin_page).to_have_url(re.compile(r"[?&]zoom=day"))
    expect(tl.zoom_link("Days")).to_have_attribute("aria-current", "true")
    admin_page.wait_for_function(
        WIDTH_CHANGED,
        arg=[f'[ecmeta_sp_mark="bar"][ecmeta_sp_ref="{issues["found"]}"]', week],
    )
    day = tl.box(tl.mark("bar", issues["found"]))["width"]
    tl.zoom_link("Months").click()
    expect(admin_page).to_have_url(re.compile(r"[?&]zoom=month"))
    admin_page.wait_for_function(
        WIDTH_CHANGED,
        arg=[f'[ecmeta_sp_mark="bar"][ecmeta_sp_ref="{issues["found"]}"]', day],
    )
    month = tl.box(tl.mark("bar", issues["found"]))["width"]
    assert day > week > month, (day, week, month)
    # No new read: the zoom is the chart's own, and the grouping links keep it.
    assert int(tl.chart.get_attribute("data-tl-drawn") or 0) == drawn
    expect(tl.group_link("Assignee")).to_have_attribute("href", re.compile(r"zoom=month"))

    # The slider changes the window too: drag across it (a brush selects a new window).
    tl.canvas.scroll_into_view_if_needed()
    before = tl.box(tl.mark("bar", issues["found"]))["x"]
    slider = tl.canvas.bounding_box()
    assert slider
    y = slider["y"] + slider["height"] - 21
    admin_page.mouse.move(slider["x"] + slider["width"] * 0.35, y)
    admin_page.mouse.down()
    admin_page.mouse.move(slider["x"] + slider["width"] * 0.55, y, steps=8)
    admin_page.mouse.up()
    admin_page.wait_for_function(
        X_CHANGED,
        arg=[f'[ecmeta_sp_mark="bar"][ecmeta_sp_ref="{issues["found"]}"]', before],
    )

    # The controller reads the span from the axis, so it holds after the drag.
    view = tl.view()
    assert view and view["width"] > 0 and view["end"] > view["start"], view
    # A resize redraws but keeps the window the user chose.
    chosen = tl.zoom_window()
    drawn = int(tl.chart.get_attribute("data-tl-drawn") or 0)
    size = admin_page.viewport_size
    assert size
    admin_page.set_viewport_size({"width": size["width"] - 40, "height": size["height"]})
    tl.wait_drawn(drawn)
    kept = tl.zoom_window()
    assert all(abs(a - b) < 86_400_000 for a, b in zip(kept, chosen, strict=True)), (chosen, kept)
    admin_page.set_viewport_size(size)

    # A grouping link asks for the zoom shown now (htmx read its href before the zoom changed).
    drawn = int(tl.chart.get_attribute("data-tl-drawn") or 0)
    tl.group_link("Assignee").click()
    expect(admin_page).to_have_url(re.compile(r"group=assignee.*zoom=month|zoom=month.*group=assignee"))
    expect(tl.chart).to_have_attribute("data-zoom", "month")
    tl.wait_drawn()
    # The focus stays on the link that was used (WCAG 2.4.3), not lost to the page.
    expect(tl.group_link("Assignee")).to_be_focused()

    # Back restores the previous view with a live chart (tooltips work), not a dead picture.
    admin_page.go_back()
    expect(admin_page).not_to_have_url(re.compile(r"group=assignee"))
    tl.wait_drawn()
    tl.mark("bar", issues["walls"]).hover()
    expect(tl.tooltip()).to_contain_text("Raise the walls")
    # The page was loaded afresh, not swapped in with its scripts run a second time.
    assert admin_page.evaluate("() => window.spTimelineBoots") == 1


def test_pan_buttons_move_the_window_with_the_keyboard(admin_page: Page, world: dict) -> None:
    """Earlier, Today and Later move the window by one span, from the keyboard alone (WCAG 2.1.1, 2.5.7).

    The position is the chart's own: no new read, and the address does not change.
    """
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    drawn = tl.wait_drawn()
    expect(tl.zooms).to_have_attribute("role", "group")
    expect(tl.pan).to_be_visible()
    expect(tl.pan).to_have_attribute("role", "group")
    url = admin_page.url
    start, end = tl.zoom_window()
    span = end - start
    assert span == pytest.approx(84 * DAY_MS)  # Weeks

    # Reach the buttons with Tab from the last zoom preset: Earlier comes next.
    tl.zoom_link("Months").focus()
    admin_page.keyboard.press("Tab")
    expect(tl.pan_button("Earlier")).to_be_focused()
    bar = f'[ecmeta_sp_mark="bar"][ecmeta_sp_ref="{world["issues"]["found"]}"]'
    bar_x = tl.box(tl.mark("bar", world["issues"]["found"]))["x"]
    admin_page.keyboard.press("Enter")
    admin_page.wait_for_function(WINDOW_MOVED, arg=start)
    earlier = tl.zoom_window()
    assert earlier[0] == pytest.approx(start - span) and earlier[1] - earlier[0] == pytest.approx(span), earlier
    expect(tl.pan_button("Earlier")).to_be_focused()
    # The bar moved on screen (right, or out of the window), and the days shown were read out.
    admin_page.wait_for_function(X_CHANGED, arg=[bar, bar_x])
    expect(tl.live).to_have_text(admin_page.evaluate(SHOWN, earlier))

    # Later, with Space, brings the same window back.
    admin_page.keyboard.press("Tab")
    admin_page.keyboard.press("Tab")
    expect(tl.pan_button("Later")).to_be_focused()
    admin_page.keyboard.press("Space")
    admin_page.wait_for_function(WINDOW_MOVED, arg=earlier[0])
    assert tl.zoom_window()[0] == pytest.approx(start)

    # Later again, then Today centres the window on today's day.
    admin_page.keyboard.press("Enter")
    admin_page.wait_for_function(WINDOW_MOVED, arg=start)
    admin_page.keyboard.press("Shift+Tab")
    expect(tl.pan_button("Today")).to_be_focused()
    admin_page.keyboard.press("Enter")
    admin_page.wait_for_function(WINDOW_MOVED, arg=start + span)
    centred = tl.zoom_window()
    today = tl.today_ms()
    # Whole days: with an even number of them the middle is half a day after today's.
    assert abs((centred[0] + centred[1]) / 2 - (today + DAY_MS / 2)) <= DAY_MS / 2, (centred, today)
    assert centred[1] - centred[0] == pytest.approx(span)

    # At the start of the axis Earlier says so (aria-disabled), keeps the focus and moves nothing.
    admin_page.keyboard.press("Shift+Tab")
    expect(tl.pan_button("Earlier")).to_be_focused()
    for _ in range(8):
        if tl.pan_button("Earlier").get_attribute("aria-disabled") == "true":
            break
        before = tl.zoom_window()[0]
        admin_page.keyboard.press("Enter")
        admin_page.wait_for_function(WINDOW_MOVED, arg=before)
    expect(tl.pan_button("Earlier")).to_have_attribute("aria-disabled", "true")
    at_start = tl.zoom_window()
    admin_page.keyboard.press("Enter")
    expect(tl.pan_button("Earlier")).to_be_focused()
    assert tl.zoom_window() == at_start
    expect(tl.live).to_have_text("Already at the start of the timeline. " + admin_page.evaluate(SHOWN, at_start))
    expect(tl.pan_button("Later")).not_to_have_attribute("aria-disabled", "true")

    # The chart was not read again and the address is the same.
    assert int(tl.chart.get_attribute("data-tl-drawn") or 0) == drawn
    assert admin_page.url == url

    # A zoom preset shows its window around today again, says so, and the buttons follow it.
    tl.zoom_link("Days").click()
    admin_page.wait_for_function(WINDOW_MOVED, arg=at_start[0])
    expect(tl.pan_button("Earlier")).not_to_have_attribute("aria-disabled", "true")
    expect(tl.live).to_have_text("Days. " + admin_page.evaluate(SHOWN, tl.zoom_window()))

    # The pure move (timeline-layout.js panRange): one span, kept inside the axis, today centred.
    out = admin_page.evaluate(
        """() => {
        const L = window.spTimeline.layout;
        const D = L.DAY_MS;
        const axis = {min: L.dayMs('2026-11-01'), max: L.dayMs('2027-03-01')};
        const view = {start: L.dayMs('2026-12-01'), end: L.dayMs('2026-12-15')};
        const iso = (r) => r && [L.isoDay(r.start), L.isoDay(r.end)];
        return {
            earlier: iso(L.panRange('earlier', view, axis, 0)),
            later: iso(L.panRange('later', view, axis, 0)),
            today: iso(L.panRange('today', view, axis, L.dayMs('2027-01-10'))),
            clampStart: iso(L.panRange('earlier', {start: axis.min + 3 * D, end: axis.min + 17 * D}, axis, 0)),
            clampEnd: iso(L.panRange('later', {start: axis.max - 20 * D, end: axis.max - 6 * D}, axis, 0)),
            todayEdge: iso(L.panRange('today', view, axis, axis.max - D)),
            whole: iso(L.panRange('later', {start: axis.min - D, end: axis.max + D}, axis, 0)),
            noToday: L.panRange('today', view, axis, NaN),
            unknown: L.panRange('sideways', view, axis, 0),
            edges: [L.panEdges({start: axis.min, end: axis.min + 14 * D}, axis),
                    L.panEdges({start: axis.max - 14 * D, end: axis.max}, axis),
                    L.panEdges(view, axis)],
        };
    }"""
    )
    assert out["earlier"] == ["2026-11-17", "2026-12-01"]
    assert out["later"] == ["2026-12-15", "2026-12-29"]
    assert out["today"] == ["2027-01-04", "2027-01-18"]  # 10 January in the middle: 6 days before, 7 after
    assert out["clampStart"] == ["2026-11-01", "2026-11-15"]
    assert out["clampEnd"] == ["2027-02-15", "2027-03-01"]
    assert out["todayEdge"] == ["2027-02-15", "2027-03-01"]
    assert out["whole"] == ["2026-11-01", "2027-03-01"]
    assert out["unknown"] is None
    assert out["noToday"] is None
    assert out["edges"] == [
        {"atStart": True, "atEnd": False},
        {"atStart": False, "atEnd": True},
        {"atStart": False, "atEnd": False},
    ]


def test_the_table_stacks_at_375px_without_sideways_scrolling(admin_page: Page, world: dict) -> None:
    """At 480px and below the rows stack: every column is on screen without scrolling the table box."""
    admin_page.set_viewport_size({"width": 375, "height": 812})
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    wrap = admin_page.locator(".sp-tl-table-wrap")
    expect(tl.table).to_be_visible()
    assert wrap.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), "the table scrolls sideways"
    assert admin_page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")

    issues = world["issues"]
    row = tl.row(issues["walls"])
    title = row.locator("td.sp-tl-title")
    title_box = title.bounding_box()
    wrap_box = wrap.bounding_box()
    assert title_box and wrap_box
    cells = {label: row.locator(f'td[data-label="{label}"]') for label in ("Start", "Due", "Status", "Done")}
    markers = row.locator("td.sp-tl-markers")
    expect(markers).to_contain_text(f"Starts before {issues['found']} ends")
    for name, cell in [*cells.items(), ("Markers", markers), ("Edit dates", tl.edit_dates(issues["walls"]))]:
        expect(cell).to_be_visible()
        box = cell.bounding_box()
        assert box, name
        # Inside the table box, and under the title: the row reads top to bottom.
        assert wrap_box["x"] - 1 <= box["x"] and box["x"] + box["width"] <= wrap_box["x"] + wrap_box["width"] + 1, (
            name,
            box,
            wrap_box,
        )
        assert box["y"] >= title_box["y"] + title_box["height"] - 1, (name, box, title_box)
    # Each value carries its column's name on screen (the header row is out of sight).
    label = cells["Due"].evaluate("el => getComputedStyle(el, '::before').content")
    assert "Due" in label, label
    assert admin_page.locator(".sp-tl-table thead").evaluate("el => el.getBoundingClientRect().height") <= 1
    # Rows still take the focus for rescheduling, and a sub-issue stays indented under its parent.
    tl.row(issues["tiles"]).scroll_into_view_if_needed()
    parent_x = tl.row(issues["roof"]).locator("th").bounding_box()
    child_x = tl.row(issues["tiles"]).locator("th").bounding_box()
    assert parent_x and child_x and child_x["x"] > parent_x["x"]


def test_grouping_reorders_without_a_reload_and_updates_the_url(admin_page: Page, world: dict) -> None:
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    issues = world["issues"]
    by_version = tl.table_refs()
    admin_page.evaluate("window.__tlSamePage = true")
    found_y = tl.box(tl.mark("bar", issues["found"]))["y"]
    walls_y = tl.box(tl.mark("bar", issues["walls"]))["y"]
    assert found_y < walls_y

    tl.group_link("Assignee").click()
    expect(admin_page).to_have_url(re.compile(r"[?&]group=assignee"))
    expect(tl.group_link("Assignee")).to_have_attribute("aria-current", "true")
    tl.wait_drawn()
    assert admin_page.evaluate("window.__tlSamePage") is True  # no full reload
    by_assignee = tl.table_refs()
    assert sorted(by_assignee) == sorted(by_version) and by_assignee != by_version
    assert by_assignee[0] == issues["walls"]
    # The chart follows: the assigned issue's lane is now above the foundation's.
    admin_page.wait_for_function(
        '([a, b]) => { const q = (r) => document.querySelector(`[ecmeta_sp_mark="bar"][ecmeta_sp_ref="${r}"]`);'
        " return q(a) && q(b) && q(a).getBoundingClientRect().y < q(b).getBoundingClientRect().y; }",
        arg=[issues["walls"], issues["found"]],
    )
    expect(admin_page.get_by_test_id("tl-live")).to_contain_text("issues on the timeline")

    admin_page.go_back()
    expect(admin_page).not_to_have_url(re.compile(r"group=assignee"))
    expect(tl.group_link("Version")).to_have_attribute("aria-current", "true")


def test_clicking_a_bar_opens_the_issue(admin_page: Page, world: dict) -> None:
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    key = world["issues"]["found"]
    tl.mark("bar", key).click()
    expect(admin_page).to_have_url(re.compile(rf"/issue/{key}/$"))


def test_a_title_with_markup_is_text_in_the_tooltip(admin_page: Page, world: dict) -> None:
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    key = world["issues"]["xss"]
    tl.mark("bar", key).hover()
    tip = tl.tooltip()
    expect(tip).to_be_visible()
    expect(tip.locator(".sp-tl-tip-title")).to_have_text(XSS_TITLE)
    expect(tip.locator("img, b")).to_have_count(0)
    assert admin_page.evaluate("window.__tlXss") is None
    # The table row and the chart's labels hold it as text as well.
    expect(tl.table.locator(f'[data-ref="{key}"] .sp-tl-title')).to_contain_text(XSS_TITLE)
    assert admin_page.locator("[data-tl-canvas] svg image, [data-tl-canvas] img").count() == 0


def test_the_page_makes_no_requests_elsewhere_and_other_pages_skip_the_bundle(admin_page: Page, world: dict) -> None:
    requests: list[str] = []
    admin_page.on("request", lambda request: requests.append(request.url))
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    admin_page.wait_for_load_state("networkidle")
    origin = re.match(r"https?://[^/]+", admin_page.url)
    assert origin
    assert all(url.startswith(origin.group(0)) for url in requests), requests
    assert any("timeline.min" in url for url in requests)
    assert any(f"/api/v1/projects/{world['key']}/timeline/" in url for url in requests)

    requests.clear()
    admin_page.goto(f"/projects/{world['key']}/calendar/")
    admin_page.wait_for_load_state("networkidle")
    assert not any("timeline.min" in url for url in requests)


def test_layout_functions(admin_page: Page, world: dict) -> None:
    """The pure mapping of timeline-layout.js, run in the page (window.spTimeline.layout)."""
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    out = admin_page.evaluate(
        """() => {
        const L = window.spTimeline.layout;
        const D = L.DAY_MS;
        const axis = {min: L.dayMs('2026-11-01'), max: L.dayMs('2027-03-01')};
        const today = L.dayMs('2026-12-05');
        const zooms = {};
        for (const zoom of ['day', 'week', 'month']) {
            const range = L.zoomRange(zoom, axis, today);
            const view = {start: range.start, end: range.end, left: 100, width: 700};
            zooms[zoom] = {
                start: L.isoDay(range.start), days: (range.end - range.start) / D,
                perDay: L.pixelsPerDay(view),
                todayX: L.xOf(today, view),
                back: L.isoDay(L.msAt(L.xOf(today, view), view)),
                threeDays: L.dayDelta(3 * L.pixelsPerDay(view) + 1, view),
                minusTwo: L.dayDelta(-2 * L.pixelsPerDay(view), view),
            };
        }
        const marks = {
            bar: L.markOf({start: '2026-12-01', due: '2026-12-03'}, today),
            milestone: L.markOf({due: '2026-12-10'}, today),
            open: L.markOf({start: '2026-12-01'}, today),
            later: L.markOf({start: '2026-12-09'}, today),
            derived: L.markOf({start: '2026-12-01', due: '2026-12-02', derived: true}, today),
            none: L.markOf({}, today),
        };
        const lanes = L.layoutLanes({
            groups: [{key: 'version:1', label: '1.0'}, {key: 'none', label: null}],
            rows: [
                {ref: 'A-1', group: 'version:1'}, {ref: 'A-2', group: 'version:1', parent: 'A-1'},
                {ref: 'A-3', group: 'none'},
            ],
        }, 'version', {none: 'No version'});
        const flat = L.layoutLanes({groups: [{key: 'all'}], rows: [{ref: 'A-1', group: 'all'}]}, 'none', {});
        return {
            zooms, marks,
            lanes: lanes.lanes.map(l => l.type === 'group' ? `# ${l.label}` : `${l.ref}:${l.depth}`),
            laneOfA3: lanes.laneOf.get('A-3'),
            flat: flat.lanes.length,
            ahead: L.dependencyPoints({x: 10, y: 10}, {x: 60, y: 40}, 8),
            behind: L.dependencyPoints({x: 60, y: 10}, {x: 30, y: 40}, 8),
            badDay: Number.isNaN(L.dayMs('2026-02-31')),
            tone: [L.markTone({closed: true}), L.markTone({markers: [{code: 'overdue'}]}),
                   L.markTone({markers: [{code: 'due_after_version'}]}), L.markTone({markers: []})],
            short: L.zoomRange('month', {min: axis.min, max: axis.min + 10 * D}, today).end === axis.min + 10 * D,
        };
    }"""
    )
    zooms = out["zooms"]
    assert [zooms[z]["days"] for z in ("day", "week", "month")] == [14, 84, 120]  # month: the whole 4-month axis
    assert zooms["day"]["start"] == "2026-12-02" and zooms["week"]["start"] == "2026-11-18"
    assert zooms["month"]["start"] == "2026-11-01"
    assert zooms["day"]["perDay"] == pytest.approx(50) and zooms["week"]["perDay"] == pytest.approx(700 / 84)
    for z in zooms.values():
        assert z["back"] == "2026-12-05" and z["threeDays"] == 3 and z["minusTwo"] == -2
    assert zooms["day"]["todayX"] == pytest.approx(100 + 3 * 50)

    day = 86400000
    marks = out["marks"]
    assert marks["bar"]["kind"] == "bar" and marks["bar"]["end"] - marks["bar"]["start"] == 3 * day
    assert marks["milestone"]["kind"] == "milestone" and marks["milestone"]["end"] - marks["milestone"]["start"] == day
    assert (
        marks["open"]["kind"] == "open" and marks["open"]["end"] - marks["open"]["start"] == 5 * day
    )  # to today's end
    assert marks["later"]["end"] - marks["later"]["start"] == day
    assert marks["derived"]["kind"] == "derived"
    assert marks["none"] is None
    assert out["lanes"] == ["# 1.0", "A-1:0", "A-2:1", "# No version", "A-3:0"]
    assert out["laneOfA3"] == 4 and out["flat"] == 1
    assert out["ahead"] == [[10, 10], [18, 10], [18, 40], [60, 40]]
    assert out["behind"] == [[60, 10], [68, 10], [68, 25], [22, 25], [22, 40], [30, 40]]
    assert out["badDay"] is True
    assert out["tone"] == ["closed", "overdue", "risk", "normal"]
    assert out["short"] is True
