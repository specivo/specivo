"""Which prepared meetings fall off a series' rule (``meeting_series_off_rule.off_rule``): no database.

The meetings given are already the candidates (scheduled, future, visible);
these tests pin the rule check alone: a meeting is off the rule when neither
the occurrence it was prepared for nor its own start is an occurrence of the
current rule. Times are in ``Asia/Bangkok`` (UTC+7, no daylight saving).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from specivo.models.meeting import Meeting
from specivo.schemas.meeting_series import SeriesRecurrence
from specivo.services import meeting_series_off_rule, meeting_series_rule
from specivo.services.meeting_series_off_rule import HORIZON, can_delete, flag_each, off_rule

pytestmark = pytest.mark.unit

BANGKOK = "Asia/Bangkok"
#: A Monday at 10:00 in Bangkok (03:00Z).
MONDAY = datetime(2027, 1, 4, 10, 0)
#: "Now" of the tests: the Friday before the first Monday.
NOW = datetime(2027, 1, 1, tzinfo=UTC)


@dataclass
class Rule:
    dtstart: datetime
    timezone: str
    recurrence: dict[str, Any] = field(default_factory=dict)


def _rule(**parts: Any) -> Rule:
    stored = meeting_series_rule.stored(SeriesRecurrence(**parts), BANGKOK)
    return Rule(meeting_series_rule.anchor(MONDAY, BANGKOK), BANGKOK, stored)


def _at(days: int, hour: int = 10) -> datetime:
    local = (MONDAY + timedelta(days=days)).replace(hour=hour)
    return local.replace(tzinfo=ZoneInfo(BANGKOK)).astimezone(UTC)


def _meeting(number: int, occurrence: datetime | None, starts: datetime | None = None) -> Meeting:
    start = starts or occurrence
    assert start is not None
    return Meeting(number=number, occurrence_at=occurrence, starts_at=start, transcript_status="none")


def test_monday_meetings_fall_off_a_tuesday_rule() -> None:
    mondays = [_meeting(n, _at(7 * n)) for n in range(3)]
    assert off_rule(_rule(freq="weekly", byday=["MO"]), mondays, NOW) == []
    tuesday = Rule(
        meeting_series_rule.anchor(MONDAY + timedelta(days=1), BANGKOK),
        BANGKOK,
        _rule(freq="weekly", byday=["TU"]).recurrence,
    )
    assert [m.number for m in off_rule(tuesday, mondays, NOW)] == [0, 1, 2]


def test_a_meeting_moved_to_a_time_the_new_rule_has_fits_again() -> None:
    # Prepared for Monday, moved to the Tuesday after; the rule then moves to Tuesday.
    moved = _meeting(1, _at(0), _at(1))
    stays = _meeting(2, _at(7))
    tuesday = _rule(freq="weekly", byday=["TU"])
    assert [m.number for m in off_rule(tuesday, [moved, stays], NOW)] == [2]


def test_a_meeting_moved_while_its_occurrence_is_still_in_the_rule_is_not_flagged() -> None:
    # Moved by hand from Monday 10:00 to Wednesday 14:00; the rule still has Monday 10:00.
    moved = _meeting(1, _at(0), _at(2, hour=14))
    assert off_rule(_rule(freq="weekly", byday=["MO"]), [moved], NOW) == []


def test_a_new_time_of_day_flags_the_meetings_at_the_old_time() -> None:
    at_ten = [_meeting(n, _at(7 * n)) for n in range(2)]
    eleven = Rule(
        meeting_series_rule.anchor(MONDAY.replace(hour=11), BANGKOK),
        BANGKOK,
        _rule(freq="weekly", byday=["MO"]).recurrence,
    )
    assert [m.number for m in off_rule(eleven, at_ten, NOW)] == [0, 1]


def test_a_meeting_past_the_rules_end_is_flagged() -> None:
    meetings = [_meeting(n, _at(7 * n)) for n in range(4)]
    two_times = _rule(freq="weekly", byday=["MO"], count=2)
    assert [m.number for m in off_rule(two_times, meetings, NOW)] == [2, 3]


def test_a_meeting_without_an_occurrence_is_checked_by_its_start() -> None:
    assert off_rule(_rule(freq="weekly", byday=["MO"]), [_meeting(1, None, _at(7))], NOW) == []
    assert [m.number for m in off_rule(_rule(freq="weekly", byday=["MO"]), [_meeting(2, None, _at(8))], NOW)] == [2]


def test_no_candidates_no_expansion() -> None:
    assert off_rule(_rule(freq="weekly", byday=["MO"]), [], NOW) == []


def test_delete_is_offered_only_without_transcript_or_recording() -> None:
    plain = _meeting(1, _at(0))
    assert can_delete(plain)
    imported = _meeting(2, _at(0))
    imported.transcript_status = "imported"
    assert not can_delete(imported)
    recorded = _meeting(3, _at(0))
    recorded.media_attachment_id = 7
    assert not can_delete(recorded)


def test_a_meeting_in_year_9999_is_not_flagged_and_does_not_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    windows: list[tuple[datetime, datetime]] = []
    real = meeting_series_rule.expand

    def spy(holder: Any, start: datetime, end: datetime) -> list[datetime]:
        windows.append((start, end))
        return real(holder, start, end)

    monkeypatch.setattr(meeting_series_rule, "expand", spy)
    far = datetime(9999, 12, 31, 23, 0, tzinfo=UTC)
    near = _meeting(1, _at(1))  # a Tuesday: off a Monday rule
    flagged = off_rule(_rule(freq="weekly", byday=["MO"]), [near, _meeting(2, far)], NOW)
    assert [m.number for m in flagged] == [1]
    # Expanded only up to the near meeting, never towards the far one.
    assert windows == [(_at(1), _at(1))]


def test_a_daily_rule_with_meetings_years_apart_expands_only_to_the_horizon(monkeypatch: pytest.MonkeyPatch) -> None:
    ends: list[datetime] = []
    real = meeting_series_rule.expand

    def spy(holder: Any, start: datetime, end: datetime) -> list[datetime]:
        ends.append(end)
        return real(holder, start, end)

    monkeypatch.setattr(meeting_series_rule, "expand", spy)
    daily = _rule(freq="daily")
    soon = _meeting(1, _at(3), _at(3, hour=15))  # occurrence still in the rule: fits
    off = _meeting(2, None, _at(400, hour=15))  # 15:00, never a daily 10:00: off
    beyond = _meeting(3, None, NOW + HORIZON + timedelta(days=3650))  # ten years past the horizon: unchecked
    assert [m.number for m in off_rule(daily, [soon, off, beyond], NOW)] == [2]
    assert ends and max(ends) <= NOW + HORIZON


def test_engine_window_end_at_the_last_instant_does_not_overflow() -> None:
    rule = _rule(freq="weekly", byday=["MO"], count=3)
    found = meeting_series_rule.expand(rule, _at(0), datetime.max.replace(tzinfo=UTC))
    assert found == [_at(0), _at(7), _at(14)]


@dataclass
class Series(Rule):
    id: int = 0


def test_a_series_the_engine_fails_on_is_skipped_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    good = Series(
        _rule(freq="weekly", byday=["TU"]).dtstart, BANGKOK, _rule(freq="weekly", byday=["TU"]).recurrence, id=1
    )
    bad = Series(good.dtstart, BANGKOK, good.recurrence, id=2)
    real = meeting_series_rule.expand

    def expand(holder: Any, start: datetime, end: datetime) -> list[datetime]:
        if getattr(holder, "id", None) == 2:
            raise OverflowError("date value out of range")
        return real(holder, start, end)

    monkeypatch.setattr(meeting_series_rule, "expand", expand)
    monday = _meeting(5, _at(0))
    found = flag_each([good, bad], {1: [monday], 2: [_meeting(6, _at(0))]}, NOW)  # type: ignore[list-item]
    assert {k: [m.number for m in v] for k, v in found.items()} == {1: [5]}
    assert meeting_series_off_rule.HORIZON == HORIZON


def test_meeting_times_past_year_2999_are_refused() -> None:
    from pydantic import ValidationError

    from specivo.schemas.meeting import MeetingCreate, MeetingUpdate

    with pytest.raises(ValidationError, match="between 1900 and 2999"):
        MeetingCreate(title="Far", starts_at=datetime(9999, 12, 31, 23, 0))
    with pytest.raises(ValidationError, match="between 1900 and 2999"):
        MeetingUpdate(lock_version=1, ends_at=datetime(3000, 1, 1))
    assert MeetingCreate(title="Near", starts_at=datetime(2999, 12, 31)).starts_at.year == 2999


def test_the_horizon_edge_is_checked_and_one_microsecond_past_it_is_not() -> None:
    rule = _rule(freq="weekly", byday=["MO"])
    edge = NOW + HORIZON  # 00:00Z: never the rule's 03:00Z, so off the rule once checked
    past = edge + timedelta(microseconds=1)
    flagged = off_rule(rule, [_meeting(1, None, edge), _meeting(2, None, past)], NOW)
    assert [m.number for m in flagged] == [1]


def _berlin(local: datetime, **parts: Any) -> Rule:
    stored = meeting_series_rule.stored(SeriesRecurrence(**parts), "Europe/Berlin")
    return Rule(meeting_series_rule.anchor(local, "Europe/Berlin"), "Europe/Berlin", stored)


def test_meetings_across_a_daylight_saving_change_still_fit() -> None:
    # Weekly Monday 10:00 Berlin from 2027-03-01; summer time starts 2027-03-28 (09:00Z, then 08:00Z).
    rule = _berlin(datetime(2027, 3, 1, 10, 0), freq="weekly", byday=["MO"])
    now = datetime(2027, 2, 26, tzinfo=UTC)
    before = _meeting(1, datetime(2027, 3, 22, 9, 0, tzinfo=UTC))
    after = _meeting(2, datetime(2027, 3, 29, 8, 0, tzinfo=UTC))
    assert off_rule(rule, [before, after], now) == []


def test_a_new_time_zone_flags_the_meetings_prepared_in_the_old_one() -> None:
    now = datetime(2027, 2, 26, tzinfo=UTC)
    berlin = _berlin(datetime(2027, 3, 1, 10, 0), freq="weekly", byday=["MO"])
    prepared = [
        _meeting(n, at) for n, at in enumerate(meeting_series_rule.expand(berlin, now, now + timedelta(days=20)))
    ]
    assert off_rule(berlin, prepared, now) == []
    # The same wall-clock rule in Bangkok (10:00 at UTC+7) has none of the Berlin instants.
    bangkok = Rule(meeting_series_rule.anchor(datetime(2027, 3, 1, 10, 0), BANGKOK), BANGKOK, berlin.recurrence)
    assert [m.number for m in off_rule(bangkok, prepared, now)] == [m.number for m in prepared]


def test_series_start_and_until_past_year_2999_are_refused() -> None:
    from pydantic import ValidationError

    from specivo.schemas.meeting_series import MeetingSeriesCreate, SeriesRecurrenceIn

    with pytest.raises(ValidationError, match="between 1900 and 2999"):
        MeetingSeriesCreate(name="Far", dtstart=datetime(9999, 1, 4, 10, 0), recurrence=SeriesRecurrence(freq="daily"))
    with pytest.raises(ValidationError, match="between 1900 and 2999"):
        SeriesRecurrenceIn(freq="daily", until=datetime(9999, 1, 1))
    with pytest.raises(ValidationError, match="between 1900 and 2999"):
        MeetingSeriesCreate(
            name="Far end",
            dtstart=datetime(2027, 1, 4, 10, 0),
            recurrence=SeriesRecurrence(freq="daily", until=datetime(9999, 1, 1)),
        )
    # A stored rule is read back as it is: only requests are checked.
    assert SeriesRecurrence(freq="daily", until=datetime(9999, 1, 1)).until is not None
