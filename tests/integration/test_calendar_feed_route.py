"""``GET /calendar/feeds/{token}.ics``: a parsed calendar with the owner's items, recurring rules that expand
to the engine's dates, ETag and 304, one 404 for every dead token, visibility, the switch and the prefix.

Bodies are always parsed with the ``icalendar`` parser and recurring events
expanded with ``dateutil.rrule`` (:mod:`tests.ics_helpers`). People are
non-admin members: Alex (``Asia/Bangkok``) and Priya (UTC). "Now" is fixed
(:data:`~tests.integration.calendar_world.NOW`, or 1 February 2027 for the
Berlin clock change).
"""

from __future__ import annotations

import logging
import secrets
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import absolute_url
from specivo.core.config import get_settings
from specivo.models.member import Member
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.services import calendar_service, project_purge
from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY, CalendarFeedService
from specivo.services.ics_service import feed_host
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurrence import expand_occurrences
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.settings_service import SettingsService
from tests.ics_helpers import by_uid, events, exdates, expand_dates, parse
from tests.integration.calendar_world import (
    BANGKOK,
    NOW,
    SECRET,
    SECRET_PATTERN,
    CalendarWorld,
    build_calendar_world,
    dated,
    dec,
    frozen_now,  # noqa: F401
)
from tests.integration.feed_helpers import fetch, fresh, make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BERLIN = ZoneInfo("Europe/Berlin")
_patterns = RecurringPatternService()


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICF")


def make_pattern(cw: CalendarWorld, subject: str, **fields: object) -> RecurringPattern:
    """A pattern of the home project assigned to Alex: weekly on Mondays at 06:00 in Bangkok unless *fields* say."""
    values: dict[str, object] = {
        "project_id": cw.home.id,
        "author_id": cw.world.admin.id,
        "name": subject,
        "template_tracker_id": cw.world.tracker_id,
        "template_subject": subject,
        "template_assigned_to_id": cw.alex.id,
        "freq": "weekly",
        "byday": ["MO"],
        "dtstart": datetime(2026, 11, 30, 6, 0, tzinfo=BANGKOK),
        "timezone": "Asia/Bangkok",
    }
    return RecurringPattern(**{**values, **fields})


def day_end(instant: datetime, zone: ZoneInfo) -> datetime:
    """The last moment of *instant*'s day in *zone*: all-day dates and instants then cover the same span."""
    next_day = instant.astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(next_day, time(), zone) - timedelta(microseconds=1)


def uid(kind: str, ident: object) -> str:
    return f"{kind}-{ident}@{feed_host()}"


def engine_days(pattern: RecurringPattern, start: datetime, end: datetime, skips=(), taken=()) -> list[date]:
    """The days the recurrence engine gives *pattern* in ``[start, end]``, in its zone, without *taken*."""
    zone = ZoneInfo(pattern.timezone)
    done = set(taken)
    spec = _patterns.build_spec(pattern)
    return [o.astimezone(zone).date() for o in expand_occurrences(spec, start, end, skips) if o not in done]


# ---------------------------------------------------------------------------
# Content
# ---------------------------------------------------------------------------


async def test_due_issues_are_all_day_events_on_their_days(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    third = await dated(db_session, cw, "Due on the third", None, dec(3), assignee=cw.alex)
    _feed, token = await make_feed(db_session, cw.alex)
    resp = await fetch(client, token)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "text/calendar; charset=utf-8"
    assert resp.headers["cache-control"] == "private, no-cache"
    cal = parse(resp.content)
    found = by_uid(cal)
    # Alex is in Bangkok: an issue due 3 December is on 3 December, as a DATE, whatever the reader's zone.
    event = found[uid("issue", third.id)]
    assert event.decoded("dtstart") == date(2026, 12, 3)
    assert event.decoded("dtend") == date(2026, 12, 4)
    assert "DTSTART;VALUE=DATE:20261203" in resp.text
    assert str(event.get("summary")) == f"{third.display_key} Due on the third"
    late = found[uid("issue", cw.issues["late_for_version"].id)]
    assert late.decoded("dtstart") == date(2026, 12, 5)
    assert str(late.get("url")) == absolute_url(f"/issue/{cw.key('late_for_version')}/")
    assert int(late.get("sequence")) == cw.issues["late_for_version"].lock_version
    # Closed issues drop out; Priya's issues are not Alex's.
    assert uid("issue", cw.issues["closed"].id) not in found
    assert uid("issue", cw.issues["due_dec_2"].id) not in found
    # The version and the sprint of Alex's projects, all-day.
    assert found[uid("version", cw.version.id)].decoded("dtstart") == dec(1)
    sprint = found[uid("sprint", cw.sprint.id)]
    assert (sprint.decoded("dtstart"), sprint.decoded("dtend")) == (date(2026, 11, 30), dec(5))


async def test_span_mode_shows_issues_from_start_to_due(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _feed, token = await make_feed(db_session, cw.alex, kinds=["issues"], issue_span="span")
    found = by_uid(parse((await fetch(client, token)).content))
    span = found[uid("issue", cw.issues["span"].id)]
    assert (span.decoded("dtstart"), span.decoded("dtend")) == (dec(4), dec(10))
    # An issue with only a due date stays on its due date; versions are not asked for.
    assert found[uid("issue", cw.issues["late_for_version"].id)].decoded("dtstart") == dec(5)
    assert uid("version", cw.version.id) not in found


async def test_events_hold_no_description_text_or_comments(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    secret_body = "Bank account 1234 for the vendor"
    await dated(db_session, cw, "With a body", None, dec(6), assignee=cw.alex, description=secret_body)
    _feed, token = await make_feed(db_session, cw.alex)
    resp = await fetch(client, token)
    assert secret_body not in resp.text
    for event in events(parse(resp.content)):
        for line in str(event.get("description")).split("\n"):
            assert line.startswith(("Status: ", "Assignee: ", "Recurring task", absolute_url("/"))), line


async def test_weekly_pattern_is_one_rrule_event_with_the_engines_dates(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _feed, token = await make_feed(db_session, cw.alex, kinds=["recurring"])
    resp = await fetch(client, token)
    found = by_uid(parse(resp.content))
    event = found[uid("pattern", cw.pattern.id)]
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO\r\n" in resp.text
    # Now is 3 December in Bangkok: the first Monday to come is 7 December.
    assert event.decoded("dtstart") == dec(7)
    # 14 December is skipped, 21 December is already an issue.
    assert exdates(event) == {dec(14), dec(21)}
    end = day_end(NOW + timedelta(days=90), BANGKOK)
    skips = [o for o in _occurrences(cw.pattern, end) if o.astimezone(BANGKOK).date() == dec(14)]
    taken = [cw.issues["generated"].original_occurrence_at]
    expected = engine_days(cw.pattern, NOW, end, skips, taken)
    assert expand_dates(event, NOW.astimezone(BANGKOK).date(), end.astimezone(BANGKOK).date()) == expected
    assert SECRET_PATTERN not in resp.text


async def test_a_hidden_generated_occurrence_is_no_exdate(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    """An issue Priya may not see leaves no EXDATE in her feed: the occurrence looks not generated yet."""
    cw.issues["generated"].is_private = True
    await db_session.commit()
    _feed, token = await make_feed(db_session, cw.priya, project=cw.home.key, kinds=["recurring"])
    event = by_uid(parse((await fetch(client, token)).content))[uid("pattern", cw.pattern.id)]
    assert exdates(event) == {dec(14)}


def _occurrences(pattern: RecurringPattern, end: datetime) -> list[datetime]:
    return expand_occurrences(_patterns.build_spec(pattern), NOW, end)


async def test_berlin_patterns_across_the_clock_change(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2027, 2, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(calendar_service, "utc_now", lambda: now)
    daily = make_pattern(
        cw,
        "Night backup check",
        freq="daily",
        byday=None,
        # 02:30 does not exist in Berlin on 28 March 2027.
        dtstart=datetime(2027, 1, 4, 2, 30, tzinfo=BERLIN),
        timezone="Europe/Berlin",
    )
    sunday = make_pattern(
        cw,
        "Week planning",
        byday=["SU"],
        dtstart=datetime(2027, 1, 3, 23, 30, tzinfo=BERLIN),
        timezone="Europe/Berlin",
    )
    db_session.add_all([daily, sunday])
    await db_session.commit()
    _feed, token = await make_feed(db_session, cw.alex, kinds=["recurring"])
    found = by_uid(parse((await fetch(client, token)).content))
    end = day_end(now + timedelta(days=90), BERLIN)
    for pattern in (daily, sunday):
        event = found[uid("pattern", pattern.id)]
        expected = engine_days(pattern, now, end)
        assert date(2027, 3, 28) in expected
        assert expand_dates(event, now.astimezone(BERLIN).date(), end.astimezone(BERLIN).date()) == expected


async def test_a_pattern_with_working_day_adjustment_is_single_events(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    saturday = make_pattern(
        cw,
        "Weekend report {{day}} {{month}}",
        byday=["SA"],
        working_day_adjustment="next",
        holiday_calendar=["2026-12-07"],
    )
    db_session.add(saturday)
    await db_session.commit()
    _feed, token = await make_feed(db_session, cw.alex, kinds=["recurring"])
    resp = await fetch(client, token)
    singles = {
        key: event for key, event in by_uid(parse(resp.content)).items() if key.startswith(f"pattern-{saturday.id}-")
    }
    assert all(event.get("rrule") is None for event in singles.values())
    days = sorted(event.decoded("dtstart") for event in singles.values())
    assert days == engine_days(saturday, NOW, NOW + timedelta(days=180))
    # Saturday 5 December moves to Monday 7 December, a holiday, so to Tuesday 8 December.
    assert days[0] == dec(8)
    assert uid("pattern", f"{saturday.id}-20261208") in singles
    assert str(singles[uid("pattern", f"{saturday.id}-20261208")].get("summary")).endswith("Weekend report 08 December")


# ---------------------------------------------------------------------------
# Visibility, evaluated as the owner at request time
# ---------------------------------------------------------------------------


async def test_private_issue_only_in_a_feed_whose_owner_may_see_it(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _mine, alex_token = await make_feed(db_session, cw.alex)
    _project, priya_token = await make_feed(db_session, cw.priya, project=cw.home.key, name="Home")
    alex = (await fetch(client, alex_token)).text
    priya = (await fetch(client, priya_token)).text
    assert cw.key("private") in alex
    assert cw.key("private") not in priya
    assert SECRET not in priya
    assert SECRET_PATTERN not in priya and SECRET_PATTERN not in alex
    assert cw.key("hidden_pred") not in priya
    # Priya's project feed has the project's other issues, Alex's included.
    assert cw.key("late_for_version") in priya


async def test_a_project_feed_turns_empty_when_its_owner_loses_the_project(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.priya, project=cw.home.key, name="Home")
    assert events(parse((await fetch(client, token)).content))
    await db_session.execute(delete(Member).where(Member.user_id == cw.priya.id, Member.project_id == cw.home.id))
    await db_session.commit()
    clear_role_cache(db_session)
    resp = await fresh(client, feed, token)
    assert resp.status_code == 200
    assert events(parse(resp.content)) == []


# ---------------------------------------------------------------------------
# Caching, ETag, 404s
# ---------------------------------------------------------------------------


async def test_an_unchanged_feed_answers_304_to_its_etag(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.alex, kinds=["issues"])
    first = await fetch(client, token)
    etag = first.headers["etag"]
    # Built again (cache dropped), the same items give the same bytes and so the same ETag.
    again = await fresh(client, feed, token)
    assert again.content == first.content and again.headers["etag"] == etag
    cached = await fetch(client, token, **{"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.content == b""
    assert cached.headers["etag"] == etag
    assert cached.headers["cache-control"] == "private, max-age=900"
    changed = await fetch(client, token, **{"If-None-Match": '"something-else"'})
    assert changed.status_code == 200


async def test_reading_records_last_access(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, token = await make_feed(db_session, cw.alex)
    assert feed.last_accessed_at is None
    await fetch(client, token)
    await db_session.refresh(feed)
    assert feed.last_accessed_at is not None


async def test_every_dead_token_gets_the_same_404(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    revoked, revoked_token = await make_feed(db_session, cw.alex, name="Revoked")
    _owner_gone, deactivated_token = await make_feed(db_session, cw.priya, name="Priya")
    rotated, old_token = await make_feed(db_session, cw.alex, name="Rotated")
    service = CalendarFeedService()
    assert (await fetch(client, revoked_token)).status_code == 200
    await service.revoke(db_session, cw.alex, revoked.id)
    await service.rotate(db_session, cw.alex, rotated.id)
    cw.priya.status = "deactivated"
    await db_session.commit()
    answers = [
        await fetch(client, token)
        for token in (secrets.token_urlsafe(32), revoked_token, deactivated_token, old_token, "short", "x" * 43 + "!")
    ]
    statuses = {resp.status_code for resp in answers}
    bodies = {resp.content for resp in answers}
    assert statuses == {404}
    assert len(bodies) == 1
    assert {resp.headers["content-type"] for resp in answers} == {"text/plain; charset=utf-8"}


async def test_a_locked_owner_keeps_the_feed(client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld) -> None:
    _feed, token = await make_feed(db_session, cw.alex)
    cw.alex.status = "locked"
    await db_session.commit()
    assert (await fetch(client, token)).status_code == 200


async def test_switched_off_the_url_answers_404(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _feed, token = await make_feed(db_session, cw.alex)
    unknown = await fetch(client, secrets.token_urlsafe(32))
    await SettingsService().set_many(db_session, {ENABLED_SETTING_KEY: "false"})
    await db_session.commit()
    off = await fetch(client, token)
    assert off.status_code == 404
    assert off.content == unknown.content


# ---------------------------------------------------------------------------
# Prefix and logs
# ---------------------------------------------------------------------------


async def test_the_feed_lives_under_the_stealth_prefix(
    monkeypatch: pytest.MonkeyPatch, db_engine, _test_connection, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    from specivo.core.database import get_db, set_engine
    from specivo.testing.conftest_base import _create_test_app, _make_test_get_db

    _feed, token = await make_feed(db_session, cw.alex)
    monkeypatch.setenv("STEALTH_PREFIX", "/hidden")
    get_settings.cache_clear()
    try:
        app = _create_test_app()
        set_engine(db_engine)
        app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            inside = await fetch(ac, token, prefix="/hidden")
            outside = await fetch(ac, token)
            assert inside.status_code == 200, inside.text
            assert outside.status_code == 404
            urls = {str(event.get("url")) for event in events(parse(inside.content))}
            assert urls and all(url.startswith(get_settings().app_url.rstrip("/") + "/hidden/") for url in urls)
    finally:
        monkeypatch.delenv("STEALTH_PREFIX")
        get_settings.cache_clear()


async def test_a_failure_answers_a_plain_500_and_logs_no_token(
    client: AsyncClient,
    db_session: AsyncSession,
    cw: CalendarWorld,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.core.logging import install_feed_token_redaction
    from specivo.services import calendar_feed_delivery

    _feed, token = await make_feed(db_session, cw.alex)

    async def broken(*_args: object, **_kwargs: object) -> bytes:
        raise RuntimeError(f"could not build /calendar/feeds/{token}.ics")

    monkeypatch.setattr(calendar_feed_delivery, "build_feed", broken)
    with caplog.at_level(logging.ERROR):
        install_feed_token_redaction()
        resp = await fetch(client, token)
    assert resp.status_code == 500
    assert resp.content == b"Internal Server Error"
    assert resp.headers["cache-control"] == "no-store"
    assert token not in resp.text
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    assert token not in caplog.text
    assert token[:8] in caplog.text


async def test_a_window_reaches_thirty_days_back_and_a_year_ahead(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    today = NOW.astimezone(BANGKOK).date()
    inside_back = await dated(db_session, cw, "Thirty days ago", None, today - timedelta(days=30), assignee=cw.alex)
    outside_back = await dated(
        db_session, cw, "Thirty-one days ago", None, today - timedelta(days=31), assignee=cw.alex
    )
    inside_ahead = await dated(db_session, cw, "In a year", None, today + timedelta(days=365), assignee=cw.alex)
    outside_ahead = await dated(db_session, cw, "After a year", None, today + timedelta(days=366), assignee=cw.alex)
    _feed, token = await make_feed(db_session, cw.alex, kinds=["issues"])
    found = by_uid(parse((await fetch(client, token)).content))
    assert uid("issue", inside_back.id) in found and uid("issue", inside_ahead.id) in found
    assert uid("issue", outside_back.id) not in found and uid("issue", outside_ahead.id) not in found


async def test_skips_after_the_feed_was_cached_show_after_the_cache_expires(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    feed, token = await make_feed(db_session, cw.alex, kinds=["recurring"])
    before = by_uid(parse((await fetch(client, token)).content))[uid("pattern", cw.pattern.id)]
    assert dec(28) not in exdates(before)
    occurrence = next(
        o for o in _occurrences(cw.pattern, NOW + timedelta(days=40)) if o.astimezone(BANGKOK).date() == dec(28)
    )
    db_session.add(RecurrenceException(recurring_pattern_id=cw.pattern.id, occurrence_at=occurrence, kind="skip"))
    await db_session.commit()
    cached = by_uid(parse((await fetch(client, token)).content))[uid("pattern", cw.pattern.id)]
    assert dec(28) not in exdates(cached)
    after = by_uid(parse((await fresh(client, feed, token)).content))[uid("pattern", cw.pattern.id)]
    assert dec(28) in exdates(after)


async def test_cached_personal_feed_drops_a_project_as_soon_as_purge_is_requested(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    issue = await dated(db_session, cw, "Due on the third", None, dec(3), assignee=cw.alex)
    _feed, token = await make_feed(db_session, cw.alex, kinds=["issues"])
    _, project_token = await make_feed(db_session, cw.alex, project=cw.home.key, kinds=["issues"])
    issue_uid = uid("issue", issue.id)
    assert issue_uid in by_uid(parse((await fetch(client, token)).content))
    assert (await fetch(client, project_token)).status_code == 200

    await project_purge.request_purge(db_session, cw.home, cw.world.admin, None)
    await db_session.commit()

    assert issue_uid not in by_uid(parse((await fetch(client, token)).content))
    assert (await fetch(client, project_token)).status_code == 404
