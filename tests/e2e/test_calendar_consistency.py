"""E2E: one date change through the reschedule dialog, read from every surface by a Bangkok and a UTC user.

Alex (language ``th``, ``Asia/Bangkok``, his browser too) moves the first issue of a chain of four to a later
due date in the dialog and applies it with the cascade. Then each surface is read as a new request, in his
browser or over HTTP with his own sign-in: the issue API, the agenda over REST, the agenda page, the month grid,
the timeline endpoint, the timeline table, the bars drawn on the chart (their pixel geometry against the day
scale, never a number the server printed), and the ICS feed parsed with ``icalendar``. All of them must show
the same calendar dates. Priya (UTC, may not see the third issue of the chain, which is private) reads the
same surfaces: the dates agree, and the private issue's key and title are nowhere in what she is sent. At the
end Alex's feed is revoked in the page and its address answers 404.

The server's clock cannot be frozen from a browser test, so the dates are offsets from the server's today (UTC):
the same chain as ``tests/integration/scenario_world.py`` with day 0 = today. Nothing here depends on the day
of the week or on a time zone offset: all dates are all-day dates.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from icalendar import Calendar
from playwright.sync_api import Browser, BrowserContext, Page, expect

from specivo.testing.e2e_base import (
    E2E_PASSWORD,
    _login_and_get_token,
    browser_session_client,
    create_issue,
    create_project,
)
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import join_as_developer
from tests.e2e.pages.reschedule_preview import ReschedulePreview
from tests.e2e.pages.timeline_page import TimelinePage

pytestmark = [pytest.mark.e2e]

Dates = tuple[date | None, date | None]

#: Start and due of each issue, in days from the server's today: before the change and after it.
BEFORE_OFFSETS: dict[str, tuple[int | None, int | None]] = {
    "a": (3, 7),
    "b": (8, 10),
    "c": (13, 15),  # private
    "d": (16, 18),
    "k1": (25, 27),
    "k2": (28, 29),
    "p": (25, 29),  # derived from its children
    "q": (None, 30),  # a due date only
}
AFTER_OFFSETS = {**BEFORE_OFFSETS, "a": (3, 12), "b": (13, 15), "c": (18, 20), "d": (21, 23)}
VERSION_OFFSET = 11  # B is due on day 10 (inside the version) before the change and on day 15 (past it) after
CHANGE_A_DUE = 12
SECRET_TITLE = "Fit the roof"


def _today() -> date:
    return datetime.now(UTC).date()


def _dates(offsets: dict[str, tuple[int | None, int | None]], today: date) -> dict[str, Dates]:
    def day(n: int | None) -> date | None:
        return today + timedelta(days=n) if n is not None else None

    return {name: (day(s), day(d)) for name, (s, d) in offsets.items()}


@dataclass
class Person:
    login: str
    token: str
    cookies: list[dict]
    api: httpx.Client
    user_id: int


@dataclass
class Journey:
    key: str
    refs: dict[str, str]
    today: date
    alex: Person
    priya: Person
    server: str

    def expected(self, after: bool) -> dict[str, Dates]:
        return _dates(AFTER_OFFSETS if after else BEFORE_OFFSETS, self.today)


def _make_user(admin: httpx.Client, server: str, prefix: str, **fields: str) -> Person:
    login = f"{prefix}_{uuid4().hex[:6]}"
    resp = admin.post(
        "/api/v1/admin/users/",
        json={
            "login": login,
            "email": f"{login}@example.com",
            "password": E2E_PASSWORD,
            "display_name": prefix.title(),
            "must_change_password": False,
            **fields,
        },
    )
    assert resp.status_code == 201, resp.text
    token, cookies = _login_and_get_token(server, login, E2E_PASSWORD)
    api = browser_session_client(server, cookies)  # creating a feed needs a browser session
    return Person(login, token, cookies, api, resp.json()["id"])


@pytest.fixture
def journey(api_client: httpx.Client, e2e_server: str) -> Iterator[Journey]:
    today = _today()
    alex = _make_user(api_client, e2e_server, "alex", language="th", timezone="Asia/Bangkok")
    priya = _make_user(api_client, e2e_server, "priya", language="en", timezone="UTC")
    key = create_project(api_client, "CVJ")["key"]
    for person in (alex, priya):
        join_as_developer(api_client, key, person.user_id)
    version = api_client.post(
        f"/api/v1/projects/{key}/versions/",
        json={"name": "1.4.0", "effective_date": (today + timedelta(days=VERSION_OFFSET)).isoformat()},
    )
    assert version.status_code == 201, version.text
    ver = version.json()["id"]
    plan = [
        ("a", "Lay the foundation", {"fixed_version_id": ver}, alex),
        ("b", "Raise the walls", {"fixed_version_id": ver}, alex),
        ("c", SECRET_TITLE, {"is_private": True}, alex),
        ("d", "Paint the facade", {}, priya),
    ]
    refs: dict[str, str] = {}
    for name, subject, extra, owner in plan:
        start, due = _dates(BEFORE_OFFSETS, today)[name]
        refs[name] = create_issue(
            api_client,
            key,
            subject,
            start_date=start.isoformat() if start else None,
            due_date=due.isoformat() if due else None,
            assigned_to_id=owner.user_id,
            **extra,
        )["key"]
    for pred, succ, delay in (("a", "b", 0), ("b", "c", 2), ("c", "d", None)):
        body = {
            "issue_to_key": refs[succ],
            "relation_type": "precedes",
            **({"delay": delay} if delay is not None else {}),
        }
        resp = api_client.post(f"/api/v1/issues/{refs[pred]}/relations/", json=body)
        assert resp.status_code == 201, resp.text
    parent = create_issue(api_client, key, "Prepare the launch", assigned_to_id=alex.user_id)
    refs["p"] = parent["key"]
    for name, subject in (("k1", "Book the venue"), ("k2", "Print the leaflets")):
        start, due = _dates(BEFORE_OFFSETS, today)[name]
        refs[name] = create_issue(
            api_client,
            key,
            subject,
            parent_id=parent["id"],
            start_date=start.isoformat(),
            due_date=due.isoformat(),
            assigned_to_id=alex.user_id,
        )["key"]
    refs["q"] = create_issue(
        api_client,
        key,
        "Renew the licence",
        due_date=_dates(BEFORE_OFFSETS, today)["q"][1].isoformat(),  # type: ignore[union-attr]
        assigned_to_id=alex.user_id,
    )["key"]
    yield Journey(key, refs, today, alex, priya, e2e_server)
    alex.api.close()
    priya.api.close()


def _context(browser: Browser, person: Person, server: str, zone: str) -> BrowserContext:
    context = browser.new_context(base_url=server, timezone_id=zone)
    context.add_cookies(person.cookies)
    return context


# ---------------------------------------------------------------------------
# Readers: each is a new request, in the browser or over HTTP
# ---------------------------------------------------------------------------


def _fold(rows: list[tuple[str, str, date]], refs: dict[str, str]) -> dict[str, Dates]:
    names = {ref: name for name, ref in refs.items()}
    found: dict[str, list[date | None]] = {}
    for ref, which, day in rows:
        if ref in names:
            found.setdefault(names[ref], [None, None])[0 if which == "start" else 1] = day
    return {name: (pair[0], pair[1]) for name, pair in found.items()}


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text[:10]) if text else None


def read_issue_api(j: Journey, who: Person) -> dict[str, Dates]:
    out: dict[str, Dates] = {}
    for name, ref in j.refs.items():
        resp = who.api.get(f"/api/v1/issues/{ref}/")
        if resp.status_code == 404:
            continue
        assert resp.status_code == 200, resp.text
        out[name] = (_day(resp.json()["start_date"]), _day(resp.json()["due_date"]))
    return out


def _window(j: Journey) -> dict[str, str]:
    return {"since": (j.today - timedelta(days=5)).isoformat(), "until": (j.today + timedelta(days=60)).isoformat()}


def read_agenda_rest(j: Journey, who: Person) -> tuple[dict[str, Dates], dict]:
    resp = who.api.get("/api/v1/agenda/", params={**_window(j), "scope": f"project:{j.key}"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    rows = [
        (i["ref"], "start" if i["kind"] == "issue_start" else "due", date.fromisoformat(i["date"]))
        for i in body["items"]
        if i["kind"] in ("issue_start", "issue_due")
    ]
    return _fold(rows, j.refs), body


def read_timeline_rest(j: Journey, who: Person) -> tuple[dict[str, Dates], dict]:
    resp = who.api.get(f"/api/v1/projects/{j.key}/timeline/", params=_window(j))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    names = {ref: name for name, ref in j.refs.items()}
    return {names[r["ref"]]: (_day(r["start"]), _day(r["due"])) for r in body["rows"] if r["ref"] in names}, body


def read_agenda_page(j: Journey, page: Page) -> dict[str, Dates]:
    page.goto(f"/projects/{j.key}/calendar/?date={(j.today - timedelta(days=2)).isoformat()}&days=56")
    expect(page.get_by_test_id("calendar")).to_be_visible()
    rows = page.evaluate(
        """() => [...document.querySelectorAll('[data-testid="cal-day"]')].flatMap(day =>
            [...day.querySelectorAll('[data-testid="cal-item"]')].map(
              item => [item.dataset.ref || '', item.dataset.kind, day.dataset.day]))"""
    )
    return _fold(
        [
            (ref, "start" if kind == "issue_start" else "due", date.fromisoformat(day))
            for ref, kind, day in rows
            if kind in ("issue_start", "issue_due")
        ],
        j.refs,
    )


def read_month_page(j: Journey, page: Page) -> tuple[dict[str, Dates], tuple[date, date]]:
    """The month holding day 13: each issue's days from the day lists in the grid, edges unknown (as the grid ends)."""
    page.goto(f"/projects/{j.key}/calendar/?view=month&date={(j.today + timedelta(days=13)).isoformat()}")
    expect(page.get_by_test_id("cal-month")).to_be_visible()
    cells = page.evaluate("() => [...document.querySelectorAll('[data-testid=\"cal-cell\"]')].map(c => c.dataset.date)")
    grid = (date.fromisoformat(min(cells)), date.fromisoformat(max(cells)))
    # Each busy day's full list is what its popover loads: the day's URL, answered alone.
    lists = page.evaluate(
        """async () => {
            const days = [...document.querySelectorAll('[data-testid="cal-cell"]:not([data-count="0"])')];
            const answers = await Promise.all(days.map(async (cell) => {
                const iso = cell.dataset.date;
                const href = cell.querySelector('[data-sp-cal-select]').href;
                const resp = await fetch(href, { headers: { 'HX-Request': 'true', 'HX-Target': 'sp-cal-pop-body' } });
                const doc = new DOMParser().parseFromString(await resp.text(), 'text/html');
                const list = doc.querySelector(`[data-testid="cal-daylist"][data-date="${iso}"]`);
                return [...(list ? list.querySelectorAll('[data-testid="cal-item"]') : [])].map(
                    (item) => [item.dataset.ref || '', item.dataset.kind, iso]);
            }));
            return answers.flat();
        }"""
    )
    return _fold(month_rows([(ref, kind, date.fromisoformat(iso)) for ref, kind, iso in lists], grid), j.refs), grid


def month_rows(lists: list[tuple[str, str, date]], grid: tuple[date, date]) -> list[tuple[str, str, date]]:
    """The start and due days the month grid tells, from its day lists as ``(ref, kind, day)``.

    The grid lists items on the dimmed days of the months around, so its first and last cell are the only days
    it cannot tell: a bar that reaches one of them may go on past it. Those dates are left out, the same ones
    ``mask`` drops from what is expected.
    """
    spans: dict[str, list[date]] = {}
    rows: list[tuple[str, str, date]] = []
    for ref, kind, day in lists:
        if kind == "issue_span":
            spans.setdefault(ref, []).append(day)
        elif kind == "issue_due" and day not in grid:
            rows.append((ref, "due", day))
    for ref, days in spans.items():
        if min(days) not in grid:
            rows.append((ref, "start", min(days)))
        if max(days) not in grid:
            rows.append((ref, "due", max(days)))
    return rows


def read_timeline_table(j: Journey, page: Page) -> dict[str, Dates]:
    tl = TimelinePage(page)
    w = _window(j)
    tl.open(j.key, f"?since={w['since']}&until={w['until']}")
    rows = page.evaluate(
        """() => [...document.querySelectorAll('[data-testid="tl-row"]')].map(r => {
            const cells = [...r.children];
            const t = c => c.querySelector('time') ? c.querySelector('time').getAttribute('datetime') : null;
            return [r.dataset.ref, t(cells[2]), t(cells[3])]; })"""
    )
    names = {ref: name for name, ref in j.refs.items()}
    return {names[ref]: (_day(start), _day(due)) for ref, start, due in rows if ref in names}


def unfold(text: str) -> str:
    """iCalendar text with its 75-octet line folds undone, so a search cannot miss a word split across one."""
    return re.sub(r"\r?\n[ \t]", "", text)


def read_ics(j: Journey, who: Person, ids: dict[str, int]) -> tuple[dict[str, Dates], str]:
    """Two new project feeds (due, span), fetched, parsed and revoked; and the text of both."""
    cals: dict[str, Calendar] = {}
    texts = []
    for span in ("due", "span"):
        made = who.api.post(
            "/api/v1/calendar-feeds/",
            json={"name": f"{span} {uuid4().hex[:4]}", "scope": "project", "project": j.key, "issue_span": span},
        )
        assert made.status_code == 201, made.text
        fetched = httpx.get(made.json()["url"], timeout=15)
        assert fetched.status_code == 200
        cals[span] = Calendar.from_ical(fetched.content)
        texts.append(unfold(fetched.text))
        assert who.api.delete(f"/api/v1/calendar-feeds/{made.json()['id']}/").status_code in (200, 204)
    out: dict[str, Dates] = {}
    by_uid = {span: {str(e.get("uid")).split("@")[0]: e for e in cal.walk("VEVENT")} for span, cal in cals.items()}
    for name, issue_id in ids.items():
        uid = f"issue-{issue_id}"
        if uid not in by_uid["due"]:
            continue
        due = by_uid["due"][uid].decoded("dtstart")
        assert type(due) is date, "an issue is an all-day event (a DATE, not a date-time)"
        first, end = by_uid["span"][uid].decoded("dtstart"), by_uid["span"][uid].decoded("dtend")
        assert end - timedelta(days=1) == due
        out[name] = (first if first != due else None, due)
    return out, "\n".join(texts)


def _issue_ids(j: Journey, api: httpx.Client) -> dict[str, int]:
    """The ids of the issues *api*'s user may see (a hidden issue answers 404 and is left out)."""
    found = {name: api.get(f"/api/v1/issues/{ref}/") for name, ref in j.refs.items()}
    return {name: resp.json()["id"] for name, resp in found.items() if resp.status_code == 200}


def _day_x(tl: TimelinePage, day: date) -> float:
    """The page x of *day*'s midnight (UTC) on the chart's own axis, from the visible span, not from any bar."""
    view = tl.view()
    assert view, "no chart"
    ms = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000)
    canvas = tl.box(tl.canvas)
    return canvas["x"] + view["left"] + (ms - view["start"]) / (view["end"] - view["start"]) * view["width"]


#: Pixels a drawn bar's box reaches past its day boundaries on each side (the mark's stroke): inset is negative.
BAR_INSET = -2.0


def read_bars(j: Journey, page: Page) -> dict[str, Dates]:
    """The bars drawn on the chart for the chain, as days: each bar's pixels against the chart's own day scale.

    The scale is the chart's axis (midnight UTC of each day), so a bar drawn a whole day or a few hours off
    (a local-midnight bug in a Bangkok browser) is measured against it: nothing the server printed is read and
    nothing is relative to another bar. A bar starts at its start day's midnight and ends at the end of its due day.
    """
    tl = TimelinePage(page)
    w = _window(j)
    tl.open(j.key, f"?since={w['since']}&until={w['until']}")
    tl.wait_drawn()
    # No zoom is forced: every bar is measured against the chart's axis as drawn, whatever span it shows.
    per_day = tl.per_day()
    tolerance = 1.0
    out: dict[str, Dates] = {}
    for name in ("a", "b", "c", "d"):
        marks = tl.mark("bar", j.refs[name])
        if marks.count() == 0:
            continue
        box = tl.box(marks)
        days_from_today = (box["x"] - _day_x(tl, j.today)) / per_day
        start = j.today + timedelta(days=round(days_from_today))
        length = round(box["width"] / per_day)
        due = start + timedelta(days=length - 1)
        overshoot_start = box["x"] - _day_x(tl, start)
        overshoot_end = (box["x"] + box["width"]) - _day_x(tl, due + timedelta(days=1))
        assert abs(overshoot_start - BAR_INSET) <= tolerance, (name, "bar starts off its day boundary", overshoot_start)
        assert abs(overshoot_end + BAR_INSET) <= tolerance, (name, "bar ends off its day boundary", overshoot_end)
        out[name] = (start, due)
    return out


def mask(expected: dict[str, Dates], first: date, last: date) -> dict[str, Dates]:
    """*expected* without the dates the month grid cannot tell: outside it, and on its first and last day."""

    def keep(day: date | None) -> date | None:
        return day if day is not None and first < day < last else None

    return {n: (keep(s), keep(d)) for n, (s, d) in expected.items() if (keep(s), keep(d)) != (None, None)}


def read_all(j: Journey, who: Person, page: Page) -> tuple[dict[str, dict[str, Dates]], tuple[date, date]]:
    ids = _issue_ids(j, who.api)
    month, grid = read_month_page(j, page)
    ics, _text = read_ics(j, who, ids)
    surfaces = {
        "issue API": read_issue_api(j, who),
        "agenda REST": read_agenda_rest(j, who)[0],
        "agenda page": read_agenda_page(j, page),
        "month view": month,
        "timeline REST": read_timeline_rest(j, who)[0],
        "timeline table": read_timeline_table(j, page),
        "ICS feed": ics,
    }
    return surfaces, (grid[0], grid[1])


def check(
    j: Journey, read: tuple[dict[str, dict[str, Dates]], tuple[date, date]], after: bool, hidden: tuple[str, ...] = ()
) -> None:
    """Every surface says the same dates; a surface lists only what it can show (the month, the bars)."""
    seen, grid = read
    wanted = {n: d for n, d in j.expected(after).items() if n not in hidden}
    bad = {}
    for surface, got in seen.items():
        want = mask(wanted, grid[0], grid[1]) if surface == "month view" else dict(wanted)
        if surface != "issue API":
            want = {n: d for n, d in want.items() if d != (None, None)}
        if got != want:
            bad[surface] = {
                n: (got.get(n), want.get(n)) for n in sorted(set(got) | set(want)) if got.get(n) != want.get(n)
            }
    assert bad == {}


# ---------------------------------------------------------------------------
# The journey
# ---------------------------------------------------------------------------


def test_one_change_through_the_dialog_reads_the_same_everywhere(browser: Browser, journey: Journey) -> None:
    j = journey
    alex_ctx = _context(browser, j.alex, j.server, "Asia/Bangkok")
    page = alex_ctx.new_page()
    tracker = ConsoleErrorTracker().attach(page)

    before = read_all(j, j.alex, page)
    check(j, before, after=False)

    # The dialog: A's due date moves; B, C and D are listed as moving with it; applied with the cascade.
    dialog = ReschedulePreview(page)
    dialog.open_issue(j.refs["a"])
    dialog.change_due((j.today + timedelta(days=CHANGE_A_DUE)).isoformat())
    dialog.expect_open()
    for name in ("b", "c", "d"):
        expect(dialog.row(j.refs[name])).to_have_count(1)
    expect(dialog.apply).to_be_enabled()
    dialog.apply_and_reload()

    after = read_all(j, j.alex, page)
    check(j, after, after=True)
    # The change is on every surface: none still shows a chain issue as before.
    for surface in ("issue API", "agenda REST", "agenda page", "timeline REST", "timeline table", "ICS feed"):
        assert all(after[0][surface][n] != before[0][surface][n] for n in ("a", "b", "c", "d")), surface

    # Markers: A and B are past version 1.4.0 now, on the agenda, the month's lists and the timeline row.
    body = read_agenda_rest(j, j.alex)[1]
    for name in ("a", "b"):
        codes = {m["code"] for i in body["items"] if i["ref"] == j.refs[name] for m in i["markers"]}
        assert "due_after_version" in codes, name
    page.goto(f"/projects/{j.key}/calendar/?date={(j.today - timedelta(days=2)).isoformat()}&days=56")
    for name in ("a", "b"):
        badge = page.locator(f'[data-testid="cal-item"][data-ref="{j.refs[name]}"] [data-marker="due_after_version"]')
        assert badge.count() >= 1, name
    TimelinePage(page).open(j.key)
    for name in ("a", "b"):
        expect(page.locator(f'tr[data-ref="{j.refs[name]}"] [data-marker="due_after_version"]').first).to_be_attached()
    assert page.locator(f'tr[data-ref="{j.refs["d"]}"] [data-marker="due_after_version"]').count() == 0

    # The bars on the chart, measured in pixels, agree with the dates.
    drawn = read_bars(j, page)
    expected = j.expected(True)
    assert drawn == {n: expected[n] for n in ("a", "b", "c", "d") if expected[n][1] <= j.today + timedelta(days=28)}
    assert set(drawn) >= {"a", "b", "c", "d"}
    tracker.assert_no_errors()
    alex_ctx.close()


def test_the_utc_user_reads_the_same_dates_and_never_the_private_issue(browser: Browser, journey: Journey) -> None:
    j = journey
    alex_ctx = _context(browser, j.alex, j.server, "Asia/Bangkok")
    dialog = ReschedulePreview(alex_ctx.new_page())
    dialog.open_issue(j.refs["a"])
    dialog.change_due((j.today + timedelta(days=CHANGE_A_DUE)).isoformat())
    dialog.expect_open()
    dialog.apply_and_reload()
    alex_ctx.close()

    priya_ctx = _context(browser, j.priya, j.server, "UTC")
    page = priya_ctx.new_page()
    seen = read_all(j, j.priya, page)
    check(j, seen, after=True, hidden=("c",))

    # Nothing she is sent names the private issue: the pages, the REST bodies and the feed text.
    ids = _issue_ids(j, j.alex.api)
    _dates_ics, ics_text = read_ics(j, j.priya, ids)
    bodies = {"ICS": ics_text}
    for url in (
        f"/projects/{j.key}/calendar/?days=56",
        f"/projects/{j.key}/calendar/?view=month&date={(j.today + timedelta(days=13)).isoformat()}",
        f"/projects/{j.key}/calendar/?view=week&date={(j.today + timedelta(days=18)).isoformat()}",
        f"/projects/{j.key}/timeline/",
    ):
        page.goto(url)
        bodies[url] = page.content()
    w = _window(j)
    bodies["agenda"] = j.priya.api.get("/api/v1/agenda/", params={**w, "scope": f"project:{j.key}"}).text
    bodies["timeline"] = j.priya.api.get(f"/api/v1/projects/{j.key}/timeline/", params=w).text
    leaked = {
        name: [
            needle
            for needle in (j.refs["c"], SECRET_TITLE)
            if re.search(rf"(?<![\w-]){re.escape(needle)}(?![\w])", text)
        ]
        for name, text in bodies.items()
    }
    assert {name: found for name, found in leaked.items() if found} == {}
    assert j.priya.api.get(f"/api/v1/issues/{j.refs['c']}/").status_code == 404
    assert TimelinePage(page).mark_of(j.refs["c"]).count() == 0
    priya_ctx.close()


def test_a_feed_made_in_the_page_is_revoked_in_the_page_and_answers_404(browser: Browser, journey: Journey) -> None:
    j = journey
    ctx = _context(browser, j.alex, j.server, "Asia/Bangkok")
    page = ctx.new_page()
    page.goto("/my/calendar-feeds/")
    page.locator("#calfeed-name").fill("Phone")
    page.locator('input[name="scope"][value="project"]').check()
    page.locator('input[name="project"]').fill(j.key)
    page.locator('input[name="issue_span"][value="span"]').check()
    page.get_by_test_id("calfeed-create").click()
    url = page.get_by_test_id("calfeed-url").input_value()
    fetched = httpx.get(url, timeout=15)
    assert fetched.status_code == 200
    cal = Calendar.from_ical(fetched.content)
    summaries = {str(e.get("summary")) for e in cal.walk("VEVENT")}
    assert f"{j.refs['a']} Lay the foundation" in summaries

    page.goto("/my/calendar-feeds/")
    page.once("dialog", lambda d: d.accept())
    page.get_by_test_id("calfeed-row").filter(has_text="Phone").get_by_test_id("calfeed-revoke").click()
    expect(page.get_by_test_id("calfeed-notice")).to_be_visible()
    assert httpx.get(url, timeout=15).status_code == 404
    ctx.close()
