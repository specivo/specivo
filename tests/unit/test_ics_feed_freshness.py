"""Freshness of a recurring event in a feed, without a database.

- ``DTSTAMP`` and ``SEQUENCE`` of an ``RRULE`` event follow its first exported
  day, never go backwards as time passes, and stay put while the day does;
- a skip stored for an instant the rule no longer produces (the anchor time
  was edited after the skip) is no ``EXDATE``: it would hide the real
  occurrence of that day;
- a stored skip never sets how far the rule is expanded (one in year 9999),
  and an extreme one raises nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from specivo.services import ics_rrule
from specivo.services.ics_patterns import EDIT_WEIGHT, SEQUENCE_EPOCH, rrule_stamp
from specivo.services.ics_rrule import export_rule
from specivo.services.recurrence import expand_occurrences, spec_from_mapping

pytestmark = pytest.mark.unit

BANGKOK = ZoneInfo("Asia/Bangkok")
NOW = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)
END = NOW + timedelta(days=90)
BERLIN = ZoneInfo("Europe/Berlin")


def weekly(hour: int) -> object:
    return spec_from_mapping(
        {
            "freq": "weekly",
            "byday": ["MO"],
            "dtstart": datetime(2026, 11, 30, hour, 0, tzinfo=BANGKOK),
            "timezone": "Asia/Bangkok",
        }
    )


def monday(day: int, hour: int) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=BANGKOK).astimezone(UTC)


# ---------------------------------------------------------------------------
# DTSTAMP and SEQUENCE
# ---------------------------------------------------------------------------


def days(day: date) -> int:
    return (day - SEQUENCE_EPOCH).days


def test_stamp_and_sequence_move_when_the_first_day_moves_later() -> None:
    changed = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    stamp_a, seq_a = rrule_stamp(changed, 3, date(2026, 12, 7))
    stamp_b, seq_b = rrule_stamp(changed, 3, date(2026, 12, 14))
    assert stamp_a == datetime(2026, 12, 7, tzinfo=UTC)
    assert stamp_b == datetime(2026, 12, 14, tzinfo=UTC)
    assert seq_a == 3 * EDIT_WEIGHT + days(date(2026, 12, 7))
    assert seq_b - seq_a == 7


def test_stamp_and_sequence_stay_while_the_first_day_stays() -> None:
    changed = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    assert rrule_stamp(changed, 2, date(2026, 12, 7)) == rrule_stamp(changed, 2, date(2026, 12, 7))


def test_a_later_edit_wins_the_stamp_and_raises_the_sequence() -> None:
    edited = datetime(2026, 12, 10, 8, 30, tzinfo=UTC)
    stamp, seq = rrule_stamp(edited, 4, date(2026, 12, 7))
    assert stamp == edited
    assert seq > rrule_stamp(None, 3, date(2026, 12, 7))[1]


def test_an_edit_that_moves_the_first_day_back_a_whole_year_still_raises_the_sequence() -> None:
    """An anchor edit can move the first day from the feed's far end back to today: the edit outweighs it."""
    today = NOW.date()
    before = rrule_stamp(None, 5, today + timedelta(days=366))[1]
    after = rrule_stamp(NOW, 6, today)[1]
    assert after > before


def test_an_anchor_moved_forward_on_a_running_series_never_lowers_the_sequence() -> None:
    """A series anchored in January, its anchor then moved to December: the first day stays, the edit counts."""
    rule = spec_from_mapping(
        {
            "freq": "weekly",
            "byday": ["MO"],
            "dtstart": datetime(2026, 1, 5, 9, 0, tzinfo=BANGKOK),
            "timezone": "Asia/Bangkok",
        }
    )
    moved = replace(rule, dtstart=datetime(2026, 12, 7, 9, 0, tzinfo=BANGKOK))
    first_before = export_rule(rule, NOW, END).dates()[0]  # type: ignore[union-attr]
    first_after = export_rule(moved, NOW, END).dates()[0]  # type: ignore[union-attr]
    assert first_before == first_after == date(2026, 12, 7)
    assert rrule_stamp(NOW, 6, first_after)[1] > rrule_stamp(None, 5, first_before)[1]


@pytest.mark.parametrize("hour", [6, 23])
def test_the_sequence_never_goes_backwards_as_days_pass(hour: int) -> None:
    """Export the same pattern on 60 consecutive days: SEQUENCE and DTSTAMP never decrease."""
    rule = weekly(hour)
    last: tuple[datetime, int] | None = None
    for offset in range(60):
        now = NOW + timedelta(days=offset)
        export = export_rule(rule, now, now + timedelta(days=365))
        assert export is not None
        current = rrule_stamp(None, 0, export.dates()[0])
        if last is not None:
            assert current[0] >= last[0] and current[1] >= last[1]
        last = current


# ---------------------------------------------------------------------------
# Stale skips
# ---------------------------------------------------------------------------


def test_a_skip_of_an_instant_the_rule_no_longer_produces_is_no_exdate() -> None:
    """The skip was stored at 06:00 on 14 December; the anchor time is now 09:00, so 14 December is real."""
    rule = weekly(9)
    stale = monday(14, 6)
    assert stale not in expand_occurrences(rule, NOW, END)
    export = export_rule(rule, NOW, END, skipped={stale})
    assert export is not None
    first, excluded = export.dates()
    assert first == date(2026, 12, 7)
    assert date(2026, 12, 14) not in excluded


def test_a_real_skip_stays_an_exdate_next_to_a_stale_one() -> None:
    rule = weekly(9)
    export = export_rule(rule, NOW, END, skipped={monday(14, 6), monday(21, 9)})
    assert export is not None
    assert export.dates()[1] == (date(2026, 12, 21),)


def test_a_real_skip_past_a_counted_end_without_skips_is_kept() -> None:
    """A skip does not consume COUNT: a rule of 2 with two skips ends on its 2nd live occurrence, 28 December.

    Without skips the rule would end on 14 December, so 21 December is a real skip only for the
    rule without its count.
    """
    rule = spec_from_mapping(
        {
            "freq": "weekly",
            "byday": ["MO"],
            "dtstart": datetime(2026, 12, 7, 9, 0, tzinfo=BANGKOK),
            "timezone": "Asia/Bangkok",
            "count": 2,
        }
    )
    export = export_rule(rule, NOW, END, skipped={monday(14, 9), monday(21, 9)})
    assert export is not None
    first, excluded = export.dates()
    assert (first, excluded) == (date(2026, 12, 7), (date(2026, 12, 14), date(2026, 12, 21)))
    assert export.rrule["UNTIL"] == [date(2026, 12, 28)]


def test_a_stale_skip_after_the_clock_change_in_berlin_is_no_exdate() -> None:
    """Sundays at 09:00 in Berlin: a skip stored at 08:00 on 28 March 2027 (summer time from that day) is stale."""
    rule = spec_from_mapping(
        {
            "freq": "weekly",
            "byday": ["SU"],
            "dtstart": datetime(2027, 3, 7, 9, 0, tzinfo=BERLIN),
            "timezone": "Europe/Berlin",
        }
    )
    now = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
    stale = datetime(2027, 3, 28, 8, 0, tzinfo=BERLIN).astimezone(UTC)
    real = datetime(2027, 4, 4, 9, 0, tzinfo=BERLIN).astimezone(UTC)
    export = export_rule(rule, now, now + timedelta(days=90), skipped={stale, real})
    assert export is not None
    assert export.dates() == (date(2027, 3, 7), (date(2027, 4, 4),))


def test_a_stale_skip_of_a_raw_rule_is_no_exdate() -> None:
    rule = spec_from_mapping(
        {
            "freq": "weekly",
            "rrule_raw": "FREQ=WEEKLY;BYDAY=MO;COUNT=4",
            "dtstart": datetime(2026, 12, 7, 9, 0, tzinfo=BANGKOK),
            "timezone": "Asia/Bangkok",
        }
    )
    export = export_rule(rule, NOW, END, skipped={monday(14, 6), monday(21, 9)})
    assert export is not None
    assert export.dates() == (date(2026, 12, 7), (date(2026, 12, 21),))


# ---------------------------------------------------------------------------
# Skips set no expansion window
# ---------------------------------------------------------------------------


def test_a_skip_in_year_9999_does_not_widen_the_expansion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every expansion stays within the export's end: a stored skip never sets how far the rule runs."""
    calls: list[tuple[datetime, datetime]] = []

    def recording(spec, start, end, exdates=()):  # type: ignore[no-untyped-def]
        calls.append((start, end))
        return expand_occurrences(spec, start, end, exdates)

    monkeypatch.setattr(ics_rrule, "expand_occurrences", recording)
    far = datetime(9999, 1, 4, 2, 0, tzinfo=UTC)
    export = export_rule(weekly(9), NOW, END, skipped={far, monday(14, 9)})
    assert export is not None
    assert export.dates()[1] == (date(2026, 12, 14),)
    assert calls and all(end <= END for _start, end in calls)


@pytest.mark.parametrize(
    "extreme",
    [datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC), datetime(1, 1, 1, tzinfo=UTC)],
)
def test_an_extreme_skip_raises_nothing(extreme: datetime) -> None:
    export = export_rule(weekly(9), NOW, END, skipped={extreme})
    assert export is not None
    assert export.dates() == (date(2026, 12, 7), ())
