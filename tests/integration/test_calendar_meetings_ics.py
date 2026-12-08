"""Meetings in the ICS feeds: single meetings in UTC, a series as one recurring event that expands to the
engine's instants across a clock change, cancelled occurrences excluded, moved ones replaced, and nothing
personal in the events.

Feeds are parsed with the ``icalendar`` parser and series expanded with
``dateutil.rrule`` in the test (:func:`instants`), then compared instant by
instant with ``expand_occurrences`` over 26 weeks: never the RRULE text.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from dateutil import rrule as dr
from httpx import AsyncClient
from icalendar import Calendar, Event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import ExternalParticipant
from specivo.models.meeting_series import MeetingSeries
from specivo.services.ics_service import FEED_MEETINGS, FeedOptions, feed_host, parse_feed_kinds
from specivo.services.meeting_series_rule import build_spec
from specivo.services.recurrence import expand_occurrences
from tests.ics_helpers import by_uid, events, parse
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.meeting_calendar_world import (  # noqa: F401
    build_calendar_meetings_world,
    frozen_clock,
    materialise,
    meeting,
    patch_meeting,
    series,
)
from tests.integration.meeting_world import World, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

WEEKS = 26


@pytest.fixture
async def world(db_session: AsyncSession, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MCI")


def uid(kind: str, ident: object) -> str:
    return f"{kind}-{ident}@{feed_host()}"


def _aware_list(event: Event, name: str) -> set[datetime]:
    raw = event.get(name)
    if raw is None:
        return set()
    out: set[datetime] = set()
    for item in raw if isinstance(raw, list) else [raw]:
        out |= {value.dt.astimezone(UTC) for value in item.dts}
    return out


def instants(cal: Calendar, series_uid: str, start: datetime, end: datetime) -> list[datetime]:
    """The instants in ``[start, end)`` the series event *series_uid* falls on, as a calendar application reads it.

    The master's ``RRULE`` expanded with ``dateutil`` from its zoned ``DTSTART``, less its ``EXDATE``s;
    each override (``RECURRENCE-ID``) replaces its occurrence with its own ``DTSTART``.
    """
    parts = [event for event in events(cal) if str(event.get("uid")) == series_uid]
    (master,) = [event for event in parts if event.get("recurrence-id") is None]
    first = master.decoded("dtstart")
    assert first.tzinfo is not None and getattr(first.tzinfo, "key", "UTC") != "UTC", "DTSTART;TZID"
    rule = dr.rrulestr(f"RRULE:{master.get('rrule').to_ical().decode()}", dtstart=first)
    found = {moment.astimezone(UTC) for moment in rule.between(start, end, inc=True) if moment < end}
    found -= _aware_list(master, "exdate")
    for override in parts:
        if override.get("recurrence-id") is None:
            continue
        replaced = override.decoded("recurrence-id").astimezone(UTC)
        assert replaced in found, "an override replaces an occurrence of the rule"
        found.discard(replaced)
        moved = override.decoded("dtstart").astimezone(UTC)
        if start <= moved < end:
            found.add(moved)
    return sorted(found)


async def _series_row(db: AsyncSession, series_id: int) -> MeetingSeries:
    row = await db.scalar(select(MeetingSeries).where(MeetingSeries.id == series_id))
    assert row is not None
    return row


async def _feed(
    db: AsyncSession, client: AsyncClient, world: World, who: str, **kwargs: object
) -> tuple[str, Calendar]:
    _feed_row, token = await make_feed(db, world.user(who), **kwargs)  # type: ignore[arg-type]
    resp = await fetch(client, token)
    assert resp.status_code == 200, resp.text
    return resp.text, parse(resp.content)


# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------


async def test_meetings_are_a_feed_kind_on_by_default() -> None:
    assert FEED_MEETINGS in parse_feed_kinds(None)
    assert FEED_MEETINGS in FeedOptions.from_stored(None).kinds
    # A feed that chose its kinds keeps its choice.
    assert FeedOptions.from_stored({"kinds": ["issues"]}).kinds == frozenset({"issues"})


# ---------------------------------------------------------------------------
# Single meetings
# ---------------------------------------------------------------------------


async def test_a_meeting_is_one_event_in_utc_with_its_location_and_link_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    guest = ExternalParticipant(project_id=world.project.id, name="Kim Lee", email="kim.lee@example.com")
    db_session.add(guest)
    await db_session.commit()
    made = await meeting(
        client,
        world,
        location="Room 4, second floor",
        agenda="Discuss the supplier contract terms",
        notes="Private notes about the budget",
        participants=[
            {"user_id": world.user("participant").id},
            {"user_id": world.user("member").id},
            {"external_participant_id": guest.id},
        ],
    )
    text, cal = await _feed(db_session, client, world, "participant")
    event = by_uid(cal)[uid("meeting", made["id"])]
    assert event.decoded("dtstart") == datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    assert event.decoded("dtend") == datetime(2026, 12, 3, 3, 45, tzinfo=UTC)
    assert "DTSTART:20261203T030000Z" in text
    assert str(event.get("location")) == "Room 4, second floor"
    assert str(event.get("summary")) == f"{world.project.key} Weekly sync"
    url = str(event.get("url"))
    assert url.endswith(f"/projects/{world.project.key}/meetings/{made['number']}/")
    assert str(event.get("description")) == url
    # Nothing personal: no attendees, no addresses, no agenda or notes, never STATUS:CANCELLED.
    for absent in (
        "ATTENDEE",
        "ORGANIZER",
        "kim.lee@example.com",
        world.user("participant").email,
        world.user("member").email,
        "supplier contract",
        "budget",
        "STATUS:CANCELLED",
    ):
        assert absent not in text, absent


async def test_a_cancelled_meeting_is_not_in_the_feed(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await meeting(client, world, status="cancelled")
    _text, cal = await _feed(db_session, client, world, "participant")
    assert uid("meeting", made["id"]) not in by_uid(cal)


async def test_the_meetings_kind_can_be_left_out(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await meeting(client, world)
    planned = await series(client, world)
    text, _cal = await _feed(db_session, client, world, "participant", kinds=["issues"])
    assert "Weekly sync" not in text and uid("meeting-series", planned["id"]) not in text


# ---------------------------------------------------------------------------
# Series as one recurring event
# ---------------------------------------------------------------------------


async def test_berlin_series_expands_to_the_engines_instants_across_the_clock_change(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    planned = await series(
        client,
        world,
        name="Berlin sync",
        title="Berlin sync",
        dtstart="2027-03-01T09:00:00",
        timezone="Europe/Berlin",
        duration_minutes=30,
    )
    # Cancel one occurrence before the clock change (28 March 2027) and one after; move one; keep one as is.
    cancelled = [datetime(2027, 3, 15, 8, 0, tzinfo=UTC), datetime(2027, 5, 3, 7, 0, tzinfo=UTC)]
    for at in cancelled:
        await materialise(client, world, planned["id"], f"{at:%Y-%m-%dT%H:%M:%SZ}", cancel=True)
    moved = await materialise(client, world, planned["id"], "2027-04-05T07:00:00Z")
    await patch_meeting(client, world, moved, starts_at="2027-04-06T11:00:00", ends_at="2027-04-06T11:30:00")
    same = await materialise(client, world, planned["id"], "2027-04-12T07:00:00Z")

    text, cal = await _feed(db_session, client, world, "participant")
    start = datetime(2027, 3, 1, 9, 0, tzinfo=berlin)
    end = start + timedelta(weeks=WEEKS)
    spec = build_spec(await _series_row(db_session, planned["id"]))
    expected = set(expand_occurrences(spec, start, end - timedelta(microseconds=1))) - set(cancelled)
    expected = (expected - {datetime(2027, 4, 5, 7, 0, tzinfo=UTC)}) | {datetime(2027, 4, 6, 9, 0, tzinfo=UTC)}
    got = instants(cal, uid("meeting-series", planned["id"]), start, end)
    assert len(got) == WEEKS - 2
    assert got == sorted(expected)
    # Wall-clock 09:00 in Berlin on both sides of the change: 08:00Z in March, 07:00Z after it.
    assert datetime(2027, 3, 22, 8, 0, tzinfo=UTC) in got and datetime(2027, 3, 29, 7, 0, tzinfo=UTC) in got

    assert "BEGIN:VTIMEZONE" in text and "TZID:Europe/Berlin" in text
    assert "DTSTART;TZID=Europe/Berlin:" in text
    series_events = [e for e in events(cal) if str(e.get("uid")) == uid("meeting-series", planned["id"])]
    # The master and one override: the moved meeting replaces its occurrence; the unchanged one adds nothing.
    assert len(series_events) == 2
    found = by_uid(cal)
    assert uid("meeting", moved["id"]) not in found and uid("meeting", same["id"]) not in found
    assert str(series_events[0].get("location")) == "Room 4"


async def test_bangkok_series_expands_to_the_engines_instants(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    planned = await series(client, world)
    await materialise(client, world, planned["id"], "2026-12-14T03:00:00Z", cancel=True)
    renamed = await materialise(client, world, planned["id"], "2026-12-21T03:00:00Z")
    await patch_meeting(client, world, renamed, title="Year-end planning")

    text, cal = await _feed(db_session, client, world, "participant")
    bangkok = ZoneInfo("Asia/Bangkok")
    # The feed reads from 30 days back; the series' first occurrence is the event's start.
    start = datetime(2026, 11, 30, 10, 0, tzinfo=bangkok)
    end = start + timedelta(weeks=WEEKS)
    spec = build_spec(await _series_row(db_session, planned["id"]))
    expected = set(expand_occurrences(spec, start, end - timedelta(microseconds=1)))
    expected.discard(datetime(2026, 12, 14, 3, 0, tzinfo=UTC))
    got = instants(cal, uid("meeting-series", planned["id"]), start, end)
    assert got == sorted(expected) and len(got) == WEEKS - 1
    assert all(moment.astimezone(bangkok).hour == 10 for moment in got)
    override = next(
        e
        for e in events(cal)
        if str(e.get("uid")) == uid("meeting-series", planned["id"]) and e.get("recurrence-id") is not None
    )
    assert str(override.get("summary")) == f"{world.project.key} Year-end planning"
    assert override.decoded("recurrence-id").astimezone(UTC) == datetime(2026, 12, 21, 3, 0, tzinfo=UTC)
    assert "TZID:Asia/Bangkok" in text


async def test_a_meeting_of_the_series_off_its_rule_is_a_single_event(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    planned = await series(client, world)
    held = await materialise(client, world, planned["id"], "2026-12-07T03:00:00Z")
    # The rule moves to Tuesdays: the meeting keeps its own time, outside the new rule.
    url = f"/api/v1/projects/{world.project.key}/meeting-series/{planned['id']}/"
    current = (await call(client, world, "manager", "GET", url)).json()
    body = {"lock_version": current["lock_version"], "recurrence": {"freq": "weekly", "byday": ["TU"]}}
    resp = await call(client, world, "manager", "PATCH", url, json=body)
    assert resp.status_code == 200, resp.text

    _text, cal = await _feed(db_session, client, world, "participant")
    found = by_uid(cal)
    assert found[uid("meeting", held["id"])].decoded("dtstart") == datetime(2026, 12, 7, 3, 0, tzinfo=UTC)
    master = found[uid("meeting-series", planned["id"])]
    assert master.decoded("dtstart").astimezone(ZoneInfo("Asia/Bangkok")).weekday() == 1


async def test_a_cancellation_beyond_the_feed_window_never_shows_the_occurrence(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # The feed reads a year ahead; the rule ends at the window's last occurrence, so an occurrence the
    # feed knows nothing about (here a cancelled one 400 days out) is not shown by an open-ended rule.
    planned = await series(client, world)
    far = datetime(2028, 1, 10, 3, 0, tzinfo=UTC)
    await materialise(client, world, planned["id"], f"{far:%Y-%m-%dT%H:%M:%SZ}", cancel=True)

    _text, cal = await _feed(db_session, client, world, "participant")
    start = datetime(2026, 11, 30, 3, 0, tzinfo=UTC)
    got = instants(cal, uid("meeting-series", planned["id"]), start, start + timedelta(days=800))
    assert far not in got
    assert got[-1] < datetime(2027, 12, 3, 0, 0, tzinfo=UTC) <= got[-1] + timedelta(weeks=1)
    master = by_uid(cal)[uid("meeting-series", planned["id"])]
    assert master.get("rrule")["UNTIL"][0] == got[-1]


async def test_a_changed_occurrence_raises_the_series_sequence(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    planned = await series(client, world)
    _text, cal = await _feed(db_session, client, world, "participant")
    before = int(by_uid(cal)[uid("meeting-series", planned["id"])].get("sequence", 0))
    made = await materialise(client, world, planned["id"], "2026-12-14T03:00:00Z")
    await patch_meeting(client, world, made, location="Room 9")
    _text, cal = await _feed(db_session, client, world, "participant")
    assert int(by_uid(cal)[uid("meeting-series", planned["id"])].get("sequence", 0)) > before
