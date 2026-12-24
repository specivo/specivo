"""A feed through a cascade and through its own life: change, revoke, rotate.

What a calendar application relies on, read from the parsed ``icalendar`` events: after a cascade the moved
issues have new dates, a higher ``SEQUENCE`` and a new ``ETag`` (so a client that sends the old one gets the
new feed, never a 304), and the issues that did not move keep their ``SEQUENCE`` and ``DTSTAMP``. Then the feed
is created over REST with a signed-in session, revoked (404, the same answer as an unknown address) and
rotated. Alex (Bangkok) and Priya (UTC) read the same dates from their own feeds; Priya's has no private issue.
"""

from __future__ import annotations

import secrets
from datetime import date

import pytest
from httpx import AsyncClient
from icalendar import Calendar, Event
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.calendar_feed_delivery import drop_cache
from specivo.services.ics_service import feed_host
from specivo.testing.browser_client import cookie_headers, open_browser_session
from tests.ics_helpers import by_uid
from tests.integration import scenario_surfaces as surf
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.scenario_support import no_ai, preview_and_apply, scenario_factory  # noqa: F401
from tests.integration.scenario_world import AFTER, CHAIN, SECRET, Scenario

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def sc(scenario_factory) -> Scenario:  # noqa: F811
    return await scenario_factory("FLC")


def events_of(sc: Scenario, cal: Calendar) -> dict[str, Event]:
    found = by_uid(cal)
    host = feed_host()
    return {
        name: found[f"issue-{issue_id}@{host}"]
        for name, issue_id in sc.ids.items()
        if f"issue-{issue_id}@{host}" in found
    }


async def test_a_cascade_gives_the_moved_issues_new_dates_a_higher_sequence_and_a_new_etag(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    feed, token = await make_feed(db_session, sc.alex, project=sc.home.key, issue_span="span")
    first = await fetch(client, token)
    before = events_of(sc, Calendar.from_ical(first.content))

    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")
    await drop_cache(feed)  # the feed's own 60-second cache; a calendar application asks every 15 minutes

    second = await fetch(client, token, **{"If-None-Match": first.headers["etag"]})

    assert second.status_code == 200  # the client's old ETag must not get a 304
    assert second.headers["etag"] != first.headers["etag"]
    after = events_of(sc, Calendar.from_ical(second.content))
    for name in CHAIN:
        start, due = AFTER[name]
        assert (after[name].decoded("dtstart"), after[name].decoded("dtend")) == (
            start,
            date.fromordinal(due.toordinal() + 1),
        )
        assert int(after[name].get("sequence")) > int(before[name].get("sequence")), name
    for name in ("k1", "k2", "q"):  # not moved: the same event, byte for byte in what a client compares
        assert int(after[name].get("sequence")) == int(before[name].get("sequence")), name
        assert after[name].decoded("dtstamp") == before[name].decoded("dtstamp"), name
        assert after[name].decoded("dtstart") == before[name].decoded("dtstart"), name
    assert before["a"].decoded("dtend") == date(2026, 11, 28)  # the old due date, 27 November, end exclusive


async def test_each_reader_has_their_own_feed_with_the_same_dates_and_not_the_private_issue(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")
    alex = events_of(sc, await surf.feed_calendar(db_session, client, sc.alex, sc, "span"))
    priya = events_of(sc, await surf.feed_calendar(db_session, client, sc.priya, sc, "span"))

    assert "c" in alex and "c" not in priya
    for name in set(priya):
        assert (priya[name].decoded("dtstart"), priya[name].decoded("dtend")) == (
            alex[name].decoded("dtstart"),
            alex[name].decoded("dtend"),
        ), name
    assert SECRET not in surf.ics_text_of(await surf.feed_calendar(db_session, client, sc.priya, sc, "span"))


#: A live browser session of each person of the scenario, by user id (filled per test).
_SESSIONS: dict[int, dict[str, str]] = {}


@pytest.fixture
async def sessions(db_session: AsyncSession, sc: Scenario) -> None:
    _SESSIONS.clear()
    for user in (sc.alex, sc.priya):
        _SESSIONS[user.id] = await open_browser_session(db_session, user)


def auth(user) -> dict[str, str]:
    """*user* in a live browser session: creating and rotating a feed needs one."""
    return cookie_headers(_SESSIONS[user.id])


async def test_create_read_rotate_and_revoke_over_rest(client: AsyncClient, sc: Scenario, sessions: None) -> None:
    made = await client.post(
        "/api/v1/calendar-feeds/",
        json={"name": "Phone", "scope": "project", "project": sc.home.key, "issue_span": "span"},
        headers=auth(sc.alex),
    )
    assert made.status_code == 201, made.text
    token = made.json()["url"].rsplit("/", 1)[1].removesuffix(".ics")
    feed_id = made.json()["id"]
    assert (await fetch(client, token)).status_code == 200

    rotated = await client.post(f"/api/v1/calendar-feeds/{feed_id}/rotate/", headers=auth(sc.alex))
    assert rotated.status_code == 200, rotated.text
    new_token = rotated.json()["url"].rsplit("/", 1)[1].removesuffix(".ics")
    old = await fetch(client, token)
    assert old.status_code == 404
    assert (await fetch(client, new_token)).status_code == 200

    revoked = await client.delete(f"/api/v1/calendar-feeds/{feed_id}/", headers=auth(sc.alex))
    assert revoked.status_code in (200, 204), revoked.text
    gone = await fetch(client, new_token)
    unknown = await fetch(client, secrets.token_urlsafe(32))
    assert gone.status_code == unknown.status_code == 404
    assert gone.content == unknown.content == old.content  # one answer for every dead address
    listed = await client.get("/api/v1/calendar-feeds/", headers=auth(sc.alex))
    assert [f["id"] for f in listed.json()] == []


async def test_another_persons_feed_is_not_theirs_to_revoke(client: AsyncClient, sc: Scenario, sessions: None) -> None:
    made = await client.post("/api/v1/calendar-feeds/", json={"name": "Mine"}, headers=auth(sc.alex))
    token = made.json()["url"].rsplit("/", 1)[1].removesuffix(".ics")

    other = await client.delete(f"/api/v1/calendar-feeds/{made.json()['id']}/", headers=auth(sc.priya))

    assert other.status_code == 404
    assert (await fetch(client, token)).status_code == 200
