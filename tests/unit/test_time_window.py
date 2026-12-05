"""The shared time window: parsing ``since`` / ``until`` / ``as_of``, the bounds, and the checks."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import TimeWindow, parse_time_bound, parse_window

pytestmark = pytest.mark.unit

BANGKOK = "Asia/Bangkok"


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def test_a_date_is_the_start_of_the_day_for_since_and_as_of_and_the_end_for_until():
    window = parse_window("2026-11-15", "2026-11-16")
    assert window.since == _utc(2026, 11, 15)
    assert window.until == _utc(2026, 11, 17)  # the end of the 16th, exclusive
    assert parse_window(as_of="2026-11-15").as_of == _utc(2026, 11, 15)


def test_a_single_day_window_holds_the_whole_day():
    window = parse_window("2026-11-15", "2026-11-15")
    assert window.contains(_utc(2026, 11, 15, 0, 0))
    assert window.contains(_utc(2026, 11, 15, 23, 59, 59))
    assert not window.contains(_utc(2026, 11, 16))
    assert not window.contains(_utc(2026, 11, 14, 23, 59, 59))


def test_an_offset_is_honoured_around_midnight_utc():
    # 2026-11-15T00:00+07:00 is 2026-11-14T17:00Z: an edge at 18:30Z on the 14th is inside.
    window = parse_window(since="2026-11-15T00:00:00+07:00")
    assert window.since == _utc(2026, 11, 14, 17)
    assert window.contains(_utc(2026, 11, 14, 18, 30))
    assert not window.contains(_utc(2026, 11, 14, 16, 59))
    assert parse_window(since="2026-11-15T09:00:00Z").since == _utc(2026, 11, 15, 9)


def test_dates_and_naive_times_are_read_in_the_readers_time_zone():
    window = parse_window("2026-11-15", "2026-11-15", tz=BANGKOK)
    assert window.since == _utc(2026, 11, 14, 17)
    assert window.until == _utc(2026, 11, 15, 17)
    assert window.contains(_utc(2026, 11, 14, 18, 30))
    assert parse_time_bound("2026-11-15T09:00", field="since", tz=BANGKOK) == _utc(2026, 11, 15, 2)
    # An explicit offset wins over the reader's zone.
    assert parse_time_bound("2026-11-15T09:00+00:00", field="since", tz=BANGKOK) == _utc(2026, 11, 15, 9)
    # An unknown zone name is UTC.
    assert parse_window("2026-11-15", tz="Not/AZone").since == _utc(2026, 11, 15)


def test_date_and_datetime_objects_are_taken_too():
    zone = ZoneInfo(BANGKOK)
    assert parse_time_bound(date(2026, 11, 15), field="since", tz=zone) == _utc(2026, 11, 14, 17)
    assert parse_time_bound(date(2026, 11, 15), field="until", end_of_day=True) == _utc(2026, 11, 16)
    assert parse_time_bound(datetime(2026, 11, 15, 9), field="since") == _utc(2026, 11, 15, 9)


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"since": "2026-11-16", "until": "2026-11-14"}, "until"),
        ({"since": "2026-11-15T10:00Z", "until": "2026-11-15T09:00Z"}, "until"),
        ({"as_of": "2026-11-15", "since": "2026-11-01"}, "as_of"),
        ({"as_of": "2026-11-15", "until": "2026-11-20"}, "as_of"),
        ({"since": "yesterday"}, "since"),
        ({"until": "2026-13-01"}, "until"),
        ({"as_of": "2026-11-15T25:00"}, "as_of"),
        ({"since": "2026-11-15" + "0" * 60}, "since"),
        ({"until": "9999-12-31"}, "until"),
    ],
)
def test_bad_windows_are_a_validation_error_naming_the_field(kwargs, field):
    with pytest.raises(ValidationError) as caught:
        parse_window(**kwargs)
    assert caught.value.status_code == 422
    assert caught.value.field == field


def test_as_of_can_be_refused_where_it_means_nothing():
    with pytest.raises(ValidationError) as caught:
        parse_window(as_of="2026-11-15", allow_as_of=False)
    assert caught.value.field == "as_of"


def test_empty_values_and_an_empty_window():
    assert parse_window(None, "", "  ") == TimeWindow()
    assert not TimeWindow().active
    assert TimeWindow().contains(None)
    assert TimeWindow().as_dict() is None
    instant = parse_window("2026-11-15T09:00Z", "2026-11-15T09:00Z")
    assert instant.active
    assert not instant.contains(_utc(2026, 11, 15, 9))


def test_as_of_keeps_what_existed_then_and_says_what_it_means():
    window = parse_window(as_of="2026-11-15")
    assert window.contains(_utc(2026, 11, 15))  # at the moment itself
    assert not window.contains(_utc(2026, 11, 15, 0, 0, 1))
    assert window.existed(_utc(2026, 11, 14))
    assert not window.existed(_utc(2026, 11, 18))
    assert not window.existed(None)
    assert window.semantics == "created_before"
    assert window.as_dict() == {"as_of": "2026-11-15T00:00:00+00:00"}
    assert parse_window("2026-11-15").semantics is None
    assert not parse_window("2026-11-15").contains(None)


def test_the_sql_clause_holds_every_bound():
    from sqlalchemy import Column, DateTime
    from sqlalchemy.dialects import postgresql

    column = Column("created_at", DateTime(timezone=True))
    text = str(parse_window("2026-11-15", "2026-11-16").clause(column).compile(dialect=postgresql.dialect()))
    assert "created_at >=" in text
    assert "created_at <" in text
    as_of = str(parse_window(as_of="2026-11-15").created_clause(column).compile(dialect=postgresql.dialect()))
    assert "created_at <=" in as_of
    assert str(TimeWindow().created_clause(column)) == "true"
