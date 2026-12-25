"""E2E: rescheduling on the project timeline by drag, by keyboard and with the date form.

Each test builds its own project over the API with explicit March 2027 dates:

- A "Lay the foundation" 1-5, B "Raise the walls" 6-10, C "Fit the roof" 11-12,
  with A precedes B precedes C (no slack: moving A later pushes both);
- D "Wire the house" 15-17 precedes E "Paint the rooms" 22-23 (four days of slack);
- M "Launch day", due 26 only (a milestone); S "Survey the site", start 2 only;
- P "Garden", a parent whose dates come from its child K "Plant the trees" 18-19;
- X "Pour the footings" 1-3, closed.

The chart shows those days whatever today is (show_span). Every result is
read back from the API (start **and** due of each issue), never only from
the chart; every drag test asserts the preview dialog opened, and the
requests it sent.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import asyncpg
import httpx
import pytest
from playwright.sync_api import Browser, Page, Request, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.conftest import VIEWPORTS
from tests.e2e.e2e_helpers import ConsoleErrorTracker, role_id
from tests.e2e.pages.reschedule_preview import ReschedulePreview
from tests.e2e.pages.timeline_page import TimelinePage

pytestmark = [pytest.mark.e2e]

PREVIEW = "/partials/scheduling/preview/"
APPLY = "/api/v1/scheduling/apply/"


@dataclass
class Site:
    key: str
    refs: dict[str, str]


def _mar(day: int) -> str:
    return f"2027-03-{day:02d}"


def _precedes(api: httpx.Client, pred: str, succ: str) -> None:
    resp = api.post(f"/api/v1/issues/{pred}/relations/", json={"issue_to_key": succ, "relation_type": "precedes"})
    assert resp.status_code == 201, resp.text


def _dates(api: httpx.Client, ref: str) -> tuple[str | None, str | None]:
    data = api.get(f"/api/v1/issues/{ref}/").json()
    return data["start_date"], data["due_date"]


def _status_id(name: str) -> int:
    """A seeded status's id (the API lists no statuses by name), read from the test database."""
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> int:
        conn = await asyncpg.connect(url)
        try:
            return int(await conn.fetchval("SELECT id FROM issue_statuses WHERE name = $1", name))
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


def _patch(api: httpx.Client, ref: str, **fields: object) -> None:
    current = api.get(f"/api/v1/issues/{ref}/").json()
    resp = api.patch(f"/api/v1/issues/{ref}/", json={**fields, "lock_version": current["lock_version"]})
    assert resp.status_code == 200, resp.text


def _join(api: httpx.Client, key: str, login: str, role: str) -> None:
    user = api.get("/api/v1/users/autocomplete/", params={"q": login}).json()[0]
    resp = api.post(f"/api/v1/projects/{key}/members/", json={"user_id": user["id"], "role_ids": [role_id(api, role)]})
    assert resp.status_code in (200, 201, 409, 422), resp.text


@pytest.fixture
def site(api_client: httpx.Client) -> Site:
    key = create_project(api_client, "TLD")["key"]

    def issue(subject: str, **fields: object) -> str:
        return create_issue(api_client, key, subject, **fields)["key"]

    refs = {
        "a": issue("Lay the foundation", start_date=_mar(1), due_date=_mar(5)),
        "b": issue("Raise the walls", start_date=_mar(6), due_date=_mar(10)),
        "c": issue("Fit the roof", start_date=_mar(11), due_date=_mar(12)),
        "d": issue("Wire the house", start_date=_mar(15), due_date=_mar(17)),
        "e": issue("Paint the rooms", start_date=_mar(22), due_date=_mar(23)),
        "m": issue("Launch day", due_date=_mar(26)),
        "s": issue("Survey the site", start_date=_mar(2)),
        "p": issue("Garden"),
        "x": issue("Pour the footings", start_date=_mar(1), due_date=_mar(3)),
    }
    parent_id = api_client.get(f"/api/v1/issues/{refs['p']}/").json()["id"]
    refs["k"] = issue("Plant the trees", start_date=_mar(18), due_date=_mar(19), parent_id=parent_id)
    _precedes(api_client, refs["a"], refs["b"])
    _precedes(api_client, refs["b"], refs["c"])
    _precedes(api_client, refs["d"], refs["e"])
    _patch(api_client, refs["x"], status_id=_status_id("Closed"))
    assert _dates(api_client, refs["c"]) == (_mar(11), _mar(12))
    return Site(key, refs)


class Sent:
    """The bodies of the preview and apply requests a page sends."""

    def __init__(self, page: Page) -> None:
        self.previews: list[dict] = []
        self.applies: list[dict] = []
        page.on("request", self._seen)

    def _seen(self, request: Request) -> None:
        if request.method != "POST":
            return
        if PREVIEW in request.url:
            self.previews.append(json.loads(request.post_data or "{}"))
        elif APPLY in request.url:
            self.applies.append(json.loads(request.post_data or "{}"))


def _open(page: Page, site: Site) -> TimelinePage:
    tl = TimelinePage(page)
    tl.open(site.key)
    drawn = tl.wait_drawn()
    tl.show_span(_mar(1), _mar(27))
    page.wait_for_function(
        "n => Number(document.querySelector('[data-sp-timeline]').getAttribute('data-tl-drawn')) >= n", arg=drawn
    )
    tl.canvas.scroll_into_view_if_needed()
    return tl


def _wait_redrawn(tl: TimelinePage, ref: str, x: float) -> None:
    """Wait until the bar of *ref* is drawn somewhere else than *x* (the chart read the new dates)."""
    tl.page.wait_for_function(
        "([sel, x]) => { const el = document.querySelector(sel);"
        " return el && Math.abs(el.getBoundingClientRect().x - x) > 3; }",
        arg=[f'[ecmeta_sp_mark="bar"][ecmeta_sp_ref="{ref}"]', x],
    )


# ---------------------------------------------------------------------------
# Drag (criteria 1, 2, 3, 5, 7)
# ---------------------------------------------------------------------------


def test_dragging_a_bar_three_days_later_previews_the_cascade_and_applies(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    a, b, c = site.refs["a"], site.refs["b"], site.refs["c"]
    bar = tl.mark("bar", a)
    before = tl.box(bar)["x"]

    # The ghost follows the pointer, snapped to days, before anything is asked.
    box = tl.box(bar)
    admin_page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    admin_page.mouse.down()
    admin_page.mouse.move(box["x"] + box["width"] / 2 + 3 * tl.per_day(), box["y"] + box["height"] / 2, steps=12)
    ghost = admin_page.get_by_test_id("tl-ghost")
    expect(ghost).to_have_attribute("data-start", _mar(4))
    expect(ghost).to_have_attribute("data-due", _mar(8))
    assert sent.previews == []
    admin_page.mouse.up()

    dialog.expect_open()
    current = api_client.get(f"/api/v1/issues/{a}/").json()["lock_version"]
    assert sent.previews[0] == {
        "changes": [{"issue": a, "start_date": _mar(4), "due_date": _mar(8), "lock_version": current}],
        "mode": "push",
    }
    expect(dialog.row(b)).to_contain_text(f"Follows {a}")
    expect(dialog.row(c)).to_contain_text(f"Follows {b}")
    expect(admin_page.get_by_test_id("reschedule-shift")).to_be_visible()
    expect(dialog.only).to_be_hidden()  # the timeline never writes one issue alone
    dialog.apply_and_wait()
    dialog.expect_closed()

    assert _dates(api_client, a) == (_mar(4), _mar(8))
    assert _dates(api_client, b) == (_mar(9), _mar(13))
    assert _dates(api_client, c) == (_mar(14), _mar(15))
    # The chart and the table show the new dates; the ghost is gone.
    _wait_redrawn(tl, a, before)
    assert abs(tl.box(tl.mark("bar", a))["x"] - (before + 3 * tl.per_day())) <= 3
    expect(tl.row(b).locator("time").first).to_have_attribute("datetime", _mar(9))
    expect(ghost).to_have_count(0)
    expect(admin_page.get_by_test_id("tl-live")).to_contain_text("The new dates are saved")
    # The focus is back on the bar's keyboard stand-in, not lost to the page.
    expect(tl.proxy(a)).to_be_focused()
    tracker.assert_no_errors()


def test_an_end_changes_only_its_date_and_a_milestone_its_due_date(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    a, m, s = site.refs["a"], site.refs["m"], site.refs["s"]

    def last_change() -> dict:
        change = dict(sent.previews[-1]["changes"][0])
        assert isinstance(change.pop("lock_version"), int)
        return change

    # The right end: the due date only.
    tl.drag(tl.mark("bar", a), 2, at="end")
    dialog.expect_open()
    assert last_change() == {"issue": a, "due_date": _mar(7)}
    dialog.cancel.click()
    dialog.expect_closed()

    # The left end: the start date only.
    tl.drag(tl.mark("bar", a), -1, at="start")
    dialog.expect_open()
    assert last_change() == {"issue": a, "start_date": "2027-02-28"}
    dialog.cancel.click()

    # A start resize never passes the due date: dragged far right it stops on the due day.
    tl.drag(tl.mark("bar", a), 9, at="start")
    dialog.expect_open()
    assert last_change() == {"issue": a, "start_date": _mar(5)}
    dialog.cancel.click()

    # A milestone moves its due date; an open bar its start date.
    tl.drag(tl.mark("milestone", m), 2)
    dialog.expect_open()
    assert last_change() == {"issue": m, "due_date": _mar(28)}
    dialog.cancel.click()

    tl.drag(tl.mark("open", s), 1)
    dialog.expect_open()
    assert last_change() == {"issue": s, "start_date": _mar(3)}
    dialog.cancel.click()
    dialog.expect_closed()

    assert sent.applies == []
    assert _dates(api_client, a) == (_mar(1), _mar(5))
    assert _dates(api_client, m) == (None, _mar(26))
    assert _dates(api_client, s) == (_mar(2), None)


def test_cancel_and_escape_leave_every_date_unchanged(admin_page: Page, site: Site, api_client: httpx.Client) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    a, b = site.refs["a"], site.refs["b"]
    bar = tl.mark("bar", a)
    before = tl.box(bar)

    # Escape during the drag: the ghost goes, nothing is asked.
    admin_page.mouse.move(before["x"] + before["width"] / 2, before["y"] + before["height"] / 2)
    admin_page.mouse.down()
    admin_page.mouse.move(before["x"] + before["width"] / 2 + 4 * tl.per_day(), before["y"] + 4, steps=10)
    expect(admin_page.get_by_test_id("tl-ghost")).to_be_visible()
    admin_page.keyboard.press("Escape")
    expect(admin_page.get_by_test_id("tl-ghost")).to_have_count(0)
    admin_page.mouse.up()
    dialog.expect_closed()

    # Cancel in the dialog: the bar stays where it was.
    tl.drag(bar, 3)
    dialog.expect_open()
    # The dialog of this drag is the positive signal: only its preview was asked, none for the cancelled drag.
    assert len(sent.previews) == 1
    dialog.cancel.click()
    dialog.expect_closed()
    expect(admin_page.get_by_test_id("tl-ghost")).to_have_count(0)
    assert abs(tl.box(bar)["x"] - before["x"]) <= 1
    # Escape in the dialog: the same.
    tl.drag(bar, 2)
    dialog.expect_open()
    admin_page.keyboard.press("Escape")
    dialog.expect_closed()

    assert sent.applies == []
    assert _dates(api_client, a) == (_mar(1), _mar(5))
    assert _dates(api_client, b) == (_mar(6), _mar(10))
    # On the issue's own page too.
    admin_page.goto(f"/issue/{a}/")
    expect(admin_page.get_by_test_id("issue-start-date")).to_have_value(_mar(1))
    expect(admin_page.get_by_test_id("issue-due-date")).to_have_value(_mar(5))


def test_parents_closed_issues_and_viewers_cannot_drag(
    admin_page: Page, auth_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    for kind, ref in (("derived", site.refs["p"]), ("bar", site.refs["x"])):
        mark = tl.mark(kind, ref)
        window = tl.zoom_window()
        tl.drag(mark, 3)
        # Pressing on a mark that does not drag pans the chart, as anywhere else on it.
        tl.wait_panned(window)
        expect(admin_page.get_by_test_id("tl-ghost")).to_have_count(0)
    # A bar that drags opens the dialog: its preview is the only one asked, none for the presses above.
    tl.drag(tl.mark("bar", site.refs["a"]), 1)
    dialog.expect_open()
    assert len(sent.previews) == 1 and sent.previews[0]["changes"][0]["issue"] == site.refs["a"]
    dialog.cancel.click()
    dialog.expect_closed()
    assert sent.applies == []
    assert _dates(api_client, site.refs["x"]) == (_mar(1), _mar(3))
    assert _dates(api_client, site.refs["k"]) == (_mar(18), _mar(19))
    # The tooltip says why.
    tl.mark("bar", site.refs["x"]).hover()
    expect(tl.tooltip()).to_contain_text("Closed: it is not rescheduled.")
    tl.mark("derived", site.refs["p"]).hover()
    expect(tl.tooltip()).to_contain_text("Parent: its dates follow its sub-issues")
    tl.mark("bar", site.refs["a"]).hover()
    expect(tl.tooltip()).to_contain_text("Drag to move it")
    # No "Edit dates" for them either.
    expect(tl.edit_dates(site.refs["p"])).to_have_count(0)
    expect(tl.edit_dates(site.refs["x"])).to_have_count(0)

    # A member who may only view: no drag, no request, no way to edit dates.
    _join(api_client, site.key, "e2e_user", "Reporter")
    viewer_sent = Sent(auth_page)
    viewer = _open(auth_page, site)
    bar = viewer.mark("bar", site.refs["a"])
    other = viewer.mark("bar", site.refs["b"])
    offset = viewer.box(other)["x"] - viewer.box(bar)["x"]
    box = viewer.box(bar)
    window = viewer.zoom_window()
    auth_page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    auth_page.mouse.down()
    auth_page.mouse.move(box["x"] + box["width"] / 2 + 3 * viewer.per_day(), box["y"] + 4, steps=10)
    auth_page.mouse.up()
    # The press was taken as a pan; then no request is left in flight (the page has no dialog to open).
    viewer.wait_panned(window)
    auth_page.wait_for_load_state("networkidle")
    # The chart may pan, but the bar keeps its place against the others: its dates did not move.
    assert abs(viewer.box(other)["x"] - viewer.box(bar)["x"] - offset) <= 1
    expect(auth_page.get_by_test_id("tl-ghost")).to_have_count(0)
    assert viewer_sent.previews == [] and viewer_sent.applies == []
    expect(auth_page.get_by_test_id("reschedule-dialog")).to_have_count(0)
    expect(auth_page.get_by_test_id("tl-edit-dates")).to_have_count(0)
    assert _dates(api_client, site.refs["a"]) == (_mar(1), _mar(5))


def test_move_followers_by_the_same_amount_moves_them_earlier_too(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    d, e = site.refs["d"], site.refs["e"]
    tl.drag(tl.mark("bar", d), -2)
    dialog.expect_open()
    # "push": E has slack, so moving D earlier leaves it where it is.
    expect(dialog.row(e)).to_have_count(0)
    admin_page.get_by_test_id("reschedule-shift").check()
    expect(dialog.row(e)).to_contain_text(f"Follows {d}")
    assert sent.previews[-1]["mode"] == "shift"
    dialog.apply_and_wait()
    assert sent.applies[-1]["mode"] == "shift"
    expect(tl.proxy(d)).to_be_focused()
    assert _dates(api_client, d) == (_mar(13), _mar(15))
    assert _dates(api_client, e) == (_mar(20), _mar(21))


def test_a_change_made_meanwhile_is_refused_and_the_chart_redrawn(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    a, b, c = site.refs["a"], site.refs["b"], site.refs["c"]
    notice = admin_page.get_by_test_id("tl-drag-notice")

    # Between the drop and Apply someone renames A: Apply is refused, nothing moves.
    tl.drag(tl.mark("bar", a), 3)
    dialog.expect_open()
    _patch(api_client, a, subject="Lay the foundation slab")
    drawn = int(tl.chart.get_attribute("data-tl-drawn") or 0)
    with admin_page.expect_response(lambda r: APPLY in r.url) as response:
        dialog.apply.click()
    assert response.value.status == 409
    dialog.expect_closed()
    expect(notice).to_be_visible()
    expect(notice).to_contain_text(f"{a} was changed meanwhile")
    tl.wait_drawn(drawn)
    assert _dates(api_client, a) == (_mar(1), _mar(5))
    assert _dates(api_client, b) == (_mar(6), _mar(10))
    assert _dates(api_client, c) == (_mar(11), _mar(12))

    # The chart is stale when A's dates changed elsewhere after it was drawn: the preview is refused.
    _patch(api_client, a, start_date=_mar(2), due_date=_mar(5))
    before = tl.box(tl.mark("bar", a))["x"]
    drawn = int(tl.chart.get_attribute("data-tl-drawn") or 0)
    tl.drag(tl.mark("bar", a), 3)
    expect(notice).to_contain_text(f"{a} was changed meanwhile")
    dialog.expect_closed()
    tl.wait_drawn(drawn)
    _wait_redrawn(tl, a, before)  # now drawn at its real start, March 2
    assert len(sent.applies) == 1
    assert _dates(api_client, a) == (_mar(2), _mar(5))
    assert _dates(api_client, b) == (_mar(6), _mar(10))


# ---------------------------------------------------------------------------
# Keyboard and form (criterion 6) and the pure rules
# ---------------------------------------------------------------------------


def test_the_keyboard_path_gives_the_same_result_as_the_drag(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    form = admin_page.get_by_test_id("tl-dates-dialog")
    a, b, c = site.refs["a"], site.refs["b"], site.refs["c"]

    # The bars' stand-ins: one Tab stop, arrow keys move between bars, Enter opens the form.
    first = tl.proxy(a)
    expect(admin_page.locator('[data-testid="tl-proxy"][tabindex="0"]')).to_have_count(1)
    first.focus()
    admin_page.keyboard.press("ArrowDown")
    expect(admin_page.locator('[data-testid="tl-proxy"]').nth(1)).to_be_focused()
    admin_page.keyboard.press("ArrowUp")
    expect(first).to_be_focused()
    expect(first).to_have_attribute("aria-label", re.compile(rf"^{a} Lay the foundation\..*Press Enter"))
    admin_page.keyboard.press("Enter")
    expect(form).to_be_visible()
    expect(form.get_by_test_id("tl-dates-start")).to_be_focused()
    admin_page.keyboard.press("Escape")
    expect(form).to_be_hidden()
    expect(first).to_be_focused()

    # Every editable row has a reachable "Edit dates" button and takes the focus itself.
    editable = tl.table.locator("tr[data-editable]")
    assert editable.count() == 8
    for i in range(editable.count()):
        button = editable.nth(i).get_by_test_id("tl-edit-dates")
        expect(button).to_be_visible()
        assert button.get_attribute("tabindex") in (None, "0")

    # The table: focus a row, Enter, change the dates, confirm, apply: all from the keyboard.
    rows = tl.table.locator('[data-testid="tl-row"]')
    expect(tl.table.locator('[data-testid="tl-row"][tabindex="0"]')).to_have_count(1)
    rows.first.focus()
    admin_page.keyboard.press("End")
    expect(rows.last).to_be_focused()
    tl.row(a).focus()
    admin_page.keyboard.press("Enter")
    expect(form).to_be_visible()
    start = form.get_by_test_id("tl-dates-start")
    expect(start).to_be_focused()
    start.fill(_mar(4))
    form.get_by_test_id("tl-dates-due").fill(_mar(8))
    admin_page.keyboard.press("Enter")
    dialog.expect_open()
    expect(dialog.row(c)).to_contain_text(f"Follows {b}")
    dialog.apply.focus()
    with admin_page.expect_response(lambda r: APPLY in r.url):
        admin_page.keyboard.press("Enter")
    dialog.expect_closed()
    expect(form).to_be_hidden()

    # The same dates as dragging the bar three days later.
    assert _dates(api_client, a) == (_mar(4), _mar(8))
    assert _dates(api_client, b) == (_mar(9), _mar(13))
    assert _dates(api_client, c) == (_mar(14), _mar(15))
    expect(tl.row(a)).to_be_focused()
    expect(tl.row(a).locator("time").first).to_have_attribute("datetime", _mar(4))
    tracker.assert_no_errors()


def test_the_edit_dates_form_checks_the_dates_and_explains_a_locked_row(
    admin_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(admin_page)
    tl = _open(admin_page, site)
    dialog = ReschedulePreview(admin_page)
    form = admin_page.get_by_test_id("tl-dates-dialog")
    m = site.refs["m"]

    tl.edit_dates(m).click()
    expect(form).to_be_visible()
    error = form.get_by_test_id("tl-dates-error")
    # Nothing changed yet.
    form.get_by_test_id("tl-dates-submit").click()
    expect(error).to_have_text("Change a date first.")
    # Nothing is wrong with either field: neither is marked invalid.
    expect(form.locator('[aria-invalid="true"]')).to_have_count(0)
    # A start after the due date.
    form.get_by_test_id("tl-dates-start").fill(_mar(28))
    form.get_by_test_id("tl-dates-submit").click()
    expect(error).to_have_text("The due date cannot be before the start date.")
    expect(form.get_by_test_id("tl-dates-due")).to_have_attribute("aria-invalid", "true")
    assert sent.previews == []
    # A good change: only the due date, through the preview.
    form.get_by_test_id("tl-dates-start").fill("")
    form.get_by_test_id("tl-dates-due").fill(_mar(27))
    form.get_by_test_id("tl-dates-submit").click()
    dialog.expect_open()
    assert {k: v for k, v in sent.previews[-1]["changes"][0].items() if k != "lock_version"} == {
        "issue": m,
        "due_date": _mar(27),
    }
    dialog.apply_and_wait()
    expect(form).to_be_hidden()
    assert _dates(api_client, m) == (None, _mar(27))
    expect(tl.edit_dates(m)).to_be_focused()
    expect(tl.row(m).locator("time").first).to_have_attribute("datetime", _mar(27))

    # A closed row: Enter opens the dialog with the reason, nothing to submit.
    tl.row(site.refs["x"]).focus()
    admin_page.keyboard.press("Enter")
    expect(form).to_be_visible()
    expect(form).to_contain_text("closed issues are not rescheduled")
    expect(form.get_by_test_id("tl-dates-submit")).to_have_count(0)
    admin_page.keyboard.press("Escape")
    expect(tl.row(site.refs["x"])).to_be_focused()


@pytest.fixture
def phone_page(browser: Browser, e2e_server: str, _admin_auth) -> Iterator[Page]:
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, viewport=VIEWPORTS["mobile"], has_touch=True, is_mobile=True)
    context.add_cookies(cookies)
    page = context.new_page()
    yield page
    context.close()


def test_on_a_phone_the_chart_does_not_drag_and_the_form_works(
    phone_page: Page, site: Site, api_client: httpx.Client
) -> None:
    sent = Sent(phone_page)
    tl = _open(phone_page, site)
    dialog = ReschedulePreview(phone_page)
    d = site.refs["d"]
    drag_on = phone_page.evaluate(
        "() => { let on = null; window.spTimeline.onTimeline((c) => { on = c.state.dragOn; }); return on; }"
    )
    assert drag_on is False
    # The bars' stand-ins leave the Tab order (the table comes first on a phone); Edit dates stays.
    expect(phone_page.locator('[data-testid="tl-proxy"][tabindex="0"]')).to_have_count(0)
    bar = tl.mark("bar", d)
    bar.scroll_into_view_if_needed()
    box = tl.box(bar)
    window = tl.zoom_window()
    phone_page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    phone_page.mouse.down()
    phone_page.mouse.move(box["x"] + box["width"] / 2 + 40, box["y"] + 4, steps=8)
    phone_page.mouse.up()
    # A toolbar pan after the gesture shows its mouseup handlers have run; then no request is left in flight.
    tl.pan_button("Later").click()
    tl.wait_panned(window)
    phone_page.wait_for_load_state("networkidle")
    expect(phone_page.get_by_test_id("tl-ghost")).to_have_count(0)
    assert sent.previews == []

    button = tl.edit_dates(d)
    button.scroll_into_view_if_needed()
    button.tap()
    form = phone_page.get_by_test_id("tl-dates-dialog")
    expect(form).to_be_visible()
    form.get_by_test_id("tl-dates-due").fill(_mar(18))
    form.get_by_test_id("tl-dates-submit").tap()
    dialog.expect_open()
    dialog.apply_and_wait()
    assert _dates(api_client, d) == (_mar(15), _mar(18))


def test_drag_rules(admin_page: Page, site: Site) -> None:
    """The pure rules of timeline-drag-rules.js, run in the page (window.spTimeline.dragRules)."""
    tl = _open(admin_page, site)
    out = admin_page.evaluate(
        """() => {
        const R = window.spTimeline.dragRules;
        const L = window.spTimeline.layout;
        const D = L.DAY_MS;
        const row = {ref: 'A-1', start: '2027-03-01', due: '2027-03-05', lock_version: 7, editable: true};
        const was = {start: row.start, due: row.due};
        const deltas = {};
        for (const zoom of ['day', 'week', 'month']) {
            const view = {start: 0, end: L.ZOOM_DAYS[zoom] * D, left: 40, width: 700};
            const per = L.pixelsPerDay(view);
            deltas[zoom] = [L.dayDelta(per * 0.49, view), L.dayDelta(per * 0.51, view),
                            L.dayDelta(per * 3.4, view), L.dayDelta(-per * 2.6, view)];
        }
        return {
            deltas,
            ops: [R.operationAt('bar', 101, 100, 200), R.operationAt('bar', 150, 100, 200),
                  R.operationAt('bar', 199, 100, 200), R.operationAt('bar', 101, 100, 104),
                  R.operationAt('milestone', 101, 100, 110), R.operationAt('open', 101, 100, 200),
                  R.operationAt('derived', 150, 100, 200)],
            move: R.draggedDates(row, R.MOVE, 3), back: R.draggedDates(row, R.MOVE, -2),
            left: R.draggedDates(row, R.START, -1), right: R.draggedDates(row, R.DUE, 2),
            leftClamp: R.draggedDates(row, R.START, 9), rightClamp: R.draggedDates(row, R.DUE, -9),
            milestone: R.draggedDates({ref: 'A-2', due: '2027-03-26'}, R.MOVE, 2),
            open: R.draggedDates({ref: 'A-3', start: '2027-03-02'}, R.MOVE, -1),
            monthEnd: R.draggedDates(row, R.DUE, 27),
            changeMove: R.changeOf(row, R.draggedDates(row, R.MOVE, 3)),
            changeRight: R.changeOf(row, R.draggedDates(row, R.DUE, 2)),
            changeNone: R.changeOf(row, R.draggedDates(row, R.MOVE, 0)),
            locked: [R.lockedReason({derived: true, editable: false}), R.lockedReason({closed: true}),
                     R.lockedReason({editable: false}), R.lockedReason(row)],
            ghost: R.ghostSpan({start: '2027-03-04', due: '2027-03-08'}),
            form: [R.formChange(row, was, {start: '2027-03-01', due: '2027-03-05'}).error,
                   R.formChange(row, was, {start: '2027-03-09', due: '2027-03-05'}).error,
                   R.formChange(row, was, {start: '', due: '2027-03-05'}).error,
                   R.formChange(row, was, {start: '2027-02-31', due: '2027-03-05'}).error,
                   R.formChange(row, was, {start: '2027-03-01', due: '2027-03-06'}).change],
        };
    }"""
    )
    for zoom, values in out["deltas"].items():
        assert values == [0, 1, 3, -3], zoom
    assert out["ops"] == ["start", "move", "due", "move", "move", "move", None]
    assert out["move"] == {"start": "2027-03-04", "due": "2027-03-08"}
    assert out["back"] == {"start": "2027-02-27", "due": "2027-03-03"}
    assert out["left"] == {"start": "2027-02-28", "due": "2027-03-05"}
    assert out["right"] == {"start": "2027-03-01", "due": "2027-03-07"}
    # Clamped: the start never passes the due date, and the due date never goes before the start.
    assert out["leftClamp"] == {"start": "2027-03-05", "due": "2027-03-05"}
    assert out["rightClamp"] == {"start": "2027-03-01", "due": "2027-03-01"}
    assert out["milestone"] == {"start": "", "due": "2027-03-28"}
    assert out["open"] == {"start": "2027-03-01", "due": ""}
    assert out["monthEnd"]["due"] == "2027-04-01"
    moved = {"issue": "A-1", "start_date": "2027-03-04", "due_date": "2027-03-08", "lock_version": 7}
    assert out["changeMove"] == moved
    assert out["changeRight"] == {"issue": "A-1", "due_date": "2027-03-07", "lock_version": 7}
    assert out["changeNone"] is None
    assert out["locked"] == ["parent", "closed", "rights", ""]
    assert out["ghost"]["kind"] == "bar" and out["ghost"]["end"] - out["ghost"]["start"] == 5 * 86_400_000
    assert out["form"][:4] == ["unchanged", "order", "required", "invalid"]
    assert out["form"][4] == {"issue": "A-1", "due_date": "2027-03-06", "lock_version": 7}
    assert tl.per_day() > 0
