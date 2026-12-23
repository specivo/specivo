"""Reading the scenario from every surface, fresh on each call: the issue API, the agenda over REST, the agenda
page, the month grid, the ICS feed and the timeline (endpoint and page).

Not a test module. Each reader returns ``{scenario name: (start, due)}`` for the scenario issues the surface
shows; a surface that does not show a date gives ``None`` for it, so the tests compare what a person sees on
each surface with the same literal dates, never one surface with another read from the same cache.

- Nothing is cached between calls: every call is a new request, and the ICS reader makes new feeds (a feed's
  own 60-second cache is per feed) and revokes them.
- Pages and feeds are read with the reader's own sign-in, in their own time zone and language.
- A surface that cannot show a date leaves it out; the tests mask the expected dates the same way
  (:func:`mask`): the month grid shows 29 November to 2 January, the agenda page the days it was asked for.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from icalendar import Calendar
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.calendar_feed_service import CalendarFeedService
from specivo.services.ics_service import feed_host
from tests.ics_helpers import by_uid, parse
from tests.integration.calendar_html import POPOVER_HEADERS, Node, busy_days, cells, day_list
from tests.integration.calendar_html import parse as parse_html
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.scenario_world import Dates, Scenario

SINCE, UNTIL = "2026-11-20", "2026-12-31"
#: The days the month view of December 2026 shows (weeks start on Sunday in en and th): 29 Nov to 2 Jan.
MONTH = (date(2026, 11, 29), date(2027, 1, 2))
#: The days the agenda page is asked for: 20 November, 56 days.
AGENDA = (date(2026, 11, 20), date(2027, 1, 14))


def bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


def mask(expected: dict[str, Dates], days: tuple[date, date] | None) -> dict[str, Dates]:
    """*expected* with every date not strictly inside *days* (first, last) left out.

    The month grid cannot tell its own first and last day: a span listed there may go on outside the grid, and
    an item cannot be told from one that starts or ends there. :func:`month_dates` leaves those days out too.
    """
    if days is None:
        return dict(expected)

    def keep(day: date | None) -> date | None:
        return day if day is not None and days[0] < day < days[1] else None

    return {name: (keep(start), keep(due)) for name, (start, due) in expected.items()}


def names_by_ref(sc: Scenario) -> dict[str, str]:
    return {ref: name for name, ref in sc.refs.items()}


def _fold(rows: list[tuple[str, str, date]], sc: Scenario) -> dict[str, Dates]:
    """(ref, "start"|"due", day) triples as ``{name: (start, due)}`` for the scenario issues; others are left out."""
    names = names_by_ref(sc)
    found: dict[str, list[date | None]] = {}
    for ref, which, day in rows:
        if ref in names:
            found.setdefault(names[ref], [None, None])[0 if which == "start" else 1] = day
    return {name: (pair[0], pair[1]) for name, pair in found.items()}


async def _get(client: AsyncClient, user: User, url: str, **params: Any) -> Response:
    return await client.get(url, params=params or None, cookies=cookie(user), headers=bearer(user))


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def issue_api(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    """Each scenario issue through ``GET /api/v1/issues/{key}/``; one the user may not see is left out (404)."""
    out: dict[str, Dates] = {}
    for name, ref in sc.refs.items():
        resp = await client.get(f"/api/v1/issues/{ref}/", headers=bearer(user))
        if resp.status_code == 404:
            continue
        assert resp.status_code == 200, (name, resp.text)
        body = resp.json()
        out[name] = (_day(body["start_date"]), _day(body["due_date"]))
    return out


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text[:10]) if text else None


async def agenda_json(
    client: AsyncClient, user: User, sc: Scenario, scope: str | None = None, **params: Any
) -> dict[str, Any]:
    """``GET /api/v1/agenda/`` over the scenario's weeks (project scope unless *scope*)."""
    query = {"since": SINCE, "until": UNTIL, "scope": scope or f"project:{sc.home.key}", **params}
    resp = await client.get("/api/v1/agenda/", params=query, headers=bearer(user))
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def agenda_dates(body: dict[str, Any], sc: Scenario) -> dict[str, Dates]:
    """The start and due dates of the scenario issues in an agenda body (``issue_start`` and ``issue_due`` items)."""
    rows = [
        (item["ref"], "start" if item["kind"] == "issue_start" else "due", date.fromisoformat(item["date"]))
        for item in body["items"]
        if item["kind"] in ("issue_start", "issue_due")
    ]
    return _fold(rows, sc)


async def agenda_rest(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    return agenda_dates(await agenda_json(client, user, sc), sc)


async def timeline_json(client: AsyncClient, user: User, sc: Scenario, **params: Any) -> dict[str, Any]:
    query = {"since": SINCE, "until": UNTIL, **params}
    resp = await client.get(f"/api/v1/projects/{sc.home.key}/timeline/", params=query, headers=bearer(user))
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def timeline_dates(body: dict[str, Any], sc: Scenario) -> dict[str, Dates]:
    names = names_by_ref(sc)
    return {names[r["ref"]]: (_day(r["start"]), _day(r["due"])) for r in body["rows"] if r["ref"] in names}


async def timeline_rest(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    return timeline_dates(await timeline_json(client, user, sc), sc)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


def project_calendar_url(sc: Scenario) -> str:
    return f"/projects/{sc.home.key}/calendar/"


async def page_html(client: AsyncClient, user: User, url: str, **params: Any) -> str:
    resp = await client.get(url, params=params or None, cookies=cookie(user), follow_redirects=False)
    assert resp.status_code == 200, (url, resp.status_code, resp.headers.get("location"))
    return resp.text


async def agenda_page_html(client: AsyncClient, user: User, sc: Scenario) -> str:
    return await page_html(client, user, project_calendar_url(sc), date=AGENDA[0].isoformat(), days=56)


def agenda_page_dates(html: str, sc: Scenario) -> dict[str, Dates]:
    """The agenda page's items: each ``cal-item`` of a day section is a start or a due item of that day."""
    rows: list[tuple[str, str, date]] = []
    for section in parse_html(html).find_all(data_testid="cal-day"):
        day = date.fromisoformat(section.attrs["data-day"])
        for item in section.find_all(data_testid="cal-item"):
            if item.attrs.get("data-kind") in ("issue_start", "issue_due"):
                which = "start" if item.attrs["data-kind"] == "issue_start" else "due"
                rows.append((item.attrs.get("data-ref", ""), which, day))
    return _fold(rows, sc)


async def agenda_page(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    return agenda_page_dates(await agenda_page_html(client, user, sc), sc)


async def month_html(client: AsyncClient, user: User, sc: Scenario) -> str:
    """The December month page, followed by the day list its popover loads for each day with items.

    The page draws each item once (its lanes, or "+N more"); the full list of a day is a request of its own.
    """
    url = project_calendar_url(sc)
    html = await page_html(client, user, url, view="month", date="2026-12-01")
    lists = []
    for iso in busy_days(html):
        resp = await client.get(
            url, params={"view": "month", "date": iso}, cookies=cookie(user), headers=POPOVER_HEADERS
        )
        assert resp.status_code == 200, (iso, resp.status_code)
        lists.append(resp.text)
    return "\n".join([html, *lists])


def month_dates(html: str, sc: Scenario) -> dict[str, Dates]:
    """The month grid's day lists (complete, whatever "+N more" hides; :func:`month_html`) as start and due dates.

    The grid draws an issue with both dates as one span listed on each of its days, and an issue with a due date
    only as a due item. A span's first and last listed day are its start and due, except at the grid's own edges,
    where the span may go on outside the grid: that end is unknown (``None``), and the tests mask it the same way
    (an issue whose start equals its due date is listed as one span day, so its two dates are one day).
    """
    spans: dict[str, list[date]] = {}
    due_only: dict[str, date] = {}
    for iso in cells(html):
        listed = day_list(html, iso)
        if listed is None:
            continue
        for item in listed.find_all(data_testid="cal-item"):
            ref, kind = item.attrs.get("data-ref", ""), item.attrs.get("data-kind")
            if kind == "issue_span":
                spans.setdefault(ref, []).append(date.fromisoformat(iso))
            elif kind == "issue_due" and MONTH[0] < date.fromisoformat(iso) < MONTH[1]:
                due_only[ref] = date.fromisoformat(iso)
    rows: list[tuple[str, str, date]] = []
    for ref, days in spans.items():
        first, last = min(days), max(days)
        if first != MONTH[0]:
            rows.append((ref, "start", first))
        if last != MONTH[1]:
            rows.append((ref, "due", last))
    rows += [(ref, "due", day) for ref, day in due_only.items()]
    return _fold(rows, sc)


async def month_page(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    return month_dates(await month_html(client, user, sc), sc)


async def timeline_page_html(client: AsyncClient, user: User, sc: Scenario) -> str:
    return await page_html(client, user, f"/projects/{sc.home.key}/timeline/", since=SINCE, until=UNTIL)


def timeline_table_dates(html: str, sc: Scenario) -> dict[str, Dates]:
    """The timeline page's table (the chart's rows as text): the ``<time datetime>`` of each row's start and due."""
    names = names_by_ref(sc)
    out: dict[str, Dates] = {}
    for row in parse_html(html).find_all(data_testid="tl-row"):
        ref = row.attrs["data-ref"]
        if ref not in names:
            continue
        cols = [c for c in row.children if c.tag in ("td", "th")]
        out[names[ref]] = (_cell_day(cols[2]), _cell_day(cols[3]))
    return out


def _cell_day(cell: Node) -> date | None:
    times = [n for n in cell.iter() if n.tag == "time"]
    return date.fromisoformat(times[0].attrs["datetime"]) if times else None


async def timeline_table(client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    return timeline_table_dates(await timeline_page_html(client, user, sc), sc)


# ---------------------------------------------------------------------------
# The ICS feed
# ---------------------------------------------------------------------------


async def feed_calendar(db: AsyncSession, client: AsyncClient, user: User, sc: Scenario, span: str) -> Calendar:
    """A new project feed of *user* (``due`` or ``span`` issues), fetched at once and revoked: a never-cached read."""
    feed, token = await make_feed(db, user, project=sc.home.key, issue_span=span, name=f"{span} feed")
    resp = await fetch(client, token)
    assert resp.status_code == 200, resp.text
    await CalendarFeedService().revoke(db, user, feed.id)
    await db.commit()
    return parse(resp.content)


async def ics(db: AsyncSession, client: AsyncClient, user: User, sc: Scenario) -> dict[str, Dates]:
    """Start and due of the scenario issues from the owner's ICS feeds, parsed with ``icalendar``.

    The "due" feed has one all-day event on each due date; the "span" feed one from start to due (the end is
    exclusive in iCalendar, so the due date is ``DTEND - 1``). An issue without a start date has no start here.
    """
    due_cal = await feed_calendar(db, client, user, sc, "due")
    span_cal = await feed_calendar(db, client, user, sc, "span")
    host = feed_host()
    out: dict[str, Dates] = {}
    due_events, span_events = by_uid(due_cal), by_uid(span_cal)
    for name, issue_id in sc.ids.items():
        uid = f"issue-{issue_id}@{host}"
        if uid not in due_events:
            continue
        due = due_events[uid].decoded("dtstart")
        assert isinstance(due, date) and not isinstance(due, datetime), "an issue is an all-day event"
        span = span_events[uid]
        first, end = span.decoded("dtstart"), span.decoded("dtend")
        assert end - timedelta(days=1) == due, (name, "the span feed ends on the due date")
        out[name] = (first if first != due else None, due)
    return out


def ics_text_of(calendar: Calendar) -> str:
    """The calendar serialized back to text, for the visibility sweep's "absent from the body".

    Lines folded at 75 octets are joined again, so a key or a title split across a fold is still found.
    """
    return re.sub(r"\r?\n[ \t]", "", calendar.to_ical().decode())
