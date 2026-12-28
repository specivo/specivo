"""Calendar feeds stay fresh: cached bodies, recurring events, sprints and span mode.

- a body cached from the options of before a change (a request that ran
  before the change committed) is never served once it is;
- a pattern's ``RRULE`` event moves its ``SEQUENCE`` and ``DTSTAMP`` when its
  first exported day moves on, and never backwards;
- a sprint has no ``lock_version``: ``SEQUENCE`` 0, ``DTSTAMP`` its last change;
- in span mode an issue with both dates costs one item of the cap, not two.

"Now" is :data:`~tests.integration.calendar_world.NOW` (3 December in Bangkok).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.recurrence_exception import RecurrenceException
from specivo.services import calendar_feed_delivery, calendar_issues, calendar_service, ics_patterns
from specivo.services.calendar_feed_delivery import deliver
from specivo.services.calendar_model import CalendarScope
from specivo.services.ics_service import SPAN_SPAN, FeedOptions, build_feed, feed_host
from tests.ics_helpers import by_uid, events, parse
from tests.integration.calendar_world import (
    BANGKOK,
    NOW,
    CalendarWorld,
    build_calendar_world,
    dated,
    dec,
    frozen_now,  # noqa: F401
)
from tests.integration.feed_helpers import make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "IFR")


def uid(kind: str, ident: object) -> str:
    return f"{kind}-{ident}@{feed_host()}"


# ---------------------------------------------------------------------------
# The cache and option changes
# ---------------------------------------------------------------------------


async def test_a_body_cached_before_an_options_change_is_not_served_after_it(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    """The race: the cache was dropped, then a request rebuilt it from the old options before the commit."""
    feed, token = await make_feed(db_session, cw.alex, kinds=["issues"])
    before = await deliver(db_session, token, now=NOW)
    assert uid("version", cw.version.id) not in by_uid(parse(before.body))
    # The old body is in the cache (as the racing request left it); the change commits without dropping it.
    feed.options = FeedOptions(frozenset({"issues", "versions"})).stored()
    await db_session.commit()
    after = await deliver(db_session, token, now=NOW)
    assert uid("version", cw.version.id) in by_uid(parse(after.body))


async def test_a_rename_is_served_at_once_too(db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, token = await make_feed(db_session, cw.alex, kinds=["issues"], name="Work phone")
    assert str(parse((await deliver(db_session, token, now=NOW)).body).get("x-wr-calname")) == "Work phone"
    feed.name = "Tablet"
    await db_session.commit()
    assert str(parse((await deliver(db_session, token, now=NOW)).body).get("x-wr-calname")) == "Tablet"


async def test_the_cache_key_follows_the_options_and_name(db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, _token = await make_feed(db_session, cw.alex, kinds=["issues"])
    first = calendar_feed_delivery._cache_key(feed)
    assert first == calendar_feed_delivery._cache_key(feed)
    feed.options = FeedOptions(frozenset({"issues"}), issue_span=SPAN_SPAN).stored()
    second = calendar_feed_delivery._cache_key(feed)
    feed.name = "Renamed"
    third = calendar_feed_delivery._cache_key(feed)
    assert len({first, second, third}) == 3
    assert all(key.startswith(f"ics:feed:{feed.id}:{feed.token_hash}:") for key in (first, second, third))


# ---------------------------------------------------------------------------
# Recurring events
# ---------------------------------------------------------------------------


async def test_the_rrule_event_moves_sequence_and_stamp_with_its_first_day(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    # The stamp is the later of the last edit and the first day: a real edit time would win from 28 Dec 2026 on.
    cw.pattern.updated_at = NOW
    await db_session.commit()
    options = FeedOptions(frozenset({"recurring"}))
    key = uid("pattern", cw.pattern.id)
    read = []
    # 7 Dec is first; a week later 14 Dec is skipped and 21 Dec generated, so 28 Dec is first.
    for now in (NOW, NOW + timedelta(days=1), NOW + timedelta(days=7)):
        body = await build_feed(db_session, cw.alex, CalendarScope("me"), options, now=now)
        event = by_uid(parse(body))[key]
        read.append((event.decoded("dtstart"), int(event.get("sequence")), event.decoded("dtstamp")))
    (day_a, seq_a, stamp_a), (day_b, seq_b, stamp_b), (day_c, seq_c, stamp_c) = read
    assert (day_a, day_b, day_c) == (dec(7), dec(7), dec(28))
    # Same first day: the same bytes.
    assert (seq_a, stamp_a) == (seq_b, stamp_b)
    assert seq_c > seq_a and stamp_c > stamp_a
    assert seq_c - seq_a == 21
    assert stamp_c.astimezone(UTC).date() == dec(28)


async def test_a_skip_in_year_9999_leaves_the_pattern_in_the_feed(db_session: AsyncSession, cw: CalendarWorld) -> None:
    far = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
    db_session.add(RecurrenceException(recurring_pattern_id=cw.pattern.id, occurrence_at=far, kind="skip"))
    await db_session.commit()
    body = await build_feed(db_session, cw.alex, CalendarScope("me"), FeedOptions(frozenset({"recurring"})))
    event = by_uid(parse(body))[uid("pattern", cw.pattern.id)]
    assert event.decoded("dtstart") == dec(7)


async def test_a_pattern_that_overflows_is_left_out_and_the_feed_still_answers(
    db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def overflow(*_args: object) -> list:
        raise OverflowError("date value out of range")

    monkeypatch.setattr(ics_patterns, "_events", overflow)
    options = FeedOptions(frozenset({"recurring", "issues"}))
    found = by_uid(parse(await build_feed(db_session, cw.alex, CalendarScope("me"), options)))
    assert uid("pattern", cw.pattern.id) not in found
    assert uid("issue", cw.issues["span"].id) in found


# ---------------------------------------------------------------------------
# Sprints
# ---------------------------------------------------------------------------


async def test_a_sprint_has_sequence_zero_and_its_last_change_as_stamp(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    """Sprints have no lock_version (no optimistic locking): an edit shows in DTSTAMP alone."""
    options = FeedOptions(frozenset({"sprints"}))
    scope = CalendarScope("project", cw.home.key)
    event = by_uid(parse(await build_feed(db_session, cw.alex, scope, options)))[uid("sprint", cw.sprint.id)]
    assert int(event.get("sequence")) == 0
    await db_session.refresh(cw.sprint)
    assert event.decoded("dtstamp") == cw.sprint.updated_at.astimezone(UTC).replace(microsecond=0)


# ---------------------------------------------------------------------------
# Span mode and the item cap
# ---------------------------------------------------------------------------


async def test_span_mode_lists_an_issue_with_both_dates_once_before_the_cap(
    db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the cap at the number of events, an issue far ahead still makes it: no item is spent twice."""
    today = NOW.astimezone(BANGKOK).date()
    ahead = await dated(db_session, cw, "Far ahead", None, today + timedelta(days=300), assignee=cw.alex)
    options = FeedOptions(frozenset({"issues"}), issue_span=SPAN_SPAN)
    scope = CalendarScope("me")
    found = events(parse(await build_feed(db_session, cw.alex, scope, options)))
    monkeypatch.setattr(calendar_issues, "MAX_ITEMS", len(found))
    monkeypatch.setattr(calendar_service, "MAX_ITEMS", len(found))
    body = await build_feed(db_session, cw.alex, scope, options)
    assert ahead.display_key.encode() in body
    span = by_uid(parse(body))[uid("issue", cw.issues["span"].id)]
    assert (span.decoded("dtstart"), span.decoded("dtend")) == (dec(4), dec(10))


async def test_span_mode_keeps_an_issue_with_a_due_date_only_on_that_date(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    options = FeedOptions(frozenset({"issues"}), issue_span=SPAN_SPAN)
    found = by_uid(parse(await build_feed(db_session, cw.alex, CalendarScope("me"), options)))
    event = found[uid("issue", cw.issues["late_for_version"].id)]
    assert (event.decoded("dtstart"), event.decoded("dtend")) == (dec(5), dec(6))


async def test_span_mode_writes_a_start_after_due_issue_on_its_due_date(
    db_session: AsyncSession, cw: CalendarWorld
) -> None:
    """Only imported rows hold a start after the due date: no inverted span, the due event stays."""
    inverted = await dated(db_session, cw, "Imported out of order", None, dec(6), assignee=cw.alex)
    inverted.start_date = dec(8)
    await db_session.commit()
    options = FeedOptions(frozenset({"issues"}), issue_span=SPAN_SPAN)
    event = by_uid(parse(await build_feed(db_session, cw.alex, CalendarScope("me"), options)))[
        uid("issue", inverted.id)
    ]
    assert (event.decoded("dtstart"), event.decoded("dtend")) == (dec(6), dec(7))
