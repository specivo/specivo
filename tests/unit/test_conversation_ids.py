"""UUID v7 ids from a row's own time, and the month bounds of the partitions they fall in."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from specivo.conversations.ids import (
    add_months,
    default_partition_name,
    month_bounds,
    month_lower_bound,
    month_of,
    month_start,
    partition_name,
    timestamp_of,
    uuid7_at,
)

pytestmark = pytest.mark.unit

BANGKOK = ZoneInfo("Asia/Bangkok")


def test_the_id_is_a_version_7_uuid_whose_time_round_trips_to_the_millisecond() -> None:
    at = datetime(2026, 12, 3, 10, 15, 30, 123456, tzinfo=UTC)
    value = uuid7_at(at)
    assert value.version == 7
    assert value.variant == uuid.RFC_4122
    assert timestamp_of(value) == at.replace(microsecond=123000)


def test_ids_sort_by_time_and_two_ids_of_one_time_differ() -> None:
    times = [datetime(2026, 12, 3, tzinfo=UTC) + timedelta(milliseconds=ms) for ms in (0, 1, 999, 1000, 86_400_000)]
    ids = [uuid7_at(t) for t in times]
    assert ids == sorted(ids)
    assert uuid7_at(times[0]) != uuid7_at(times[0])


def test_a_time_in_another_zone_belongs_to_its_utc_month() -> None:
    # 07:00 on 1 January in Bangkok is still 31 December in UTC.
    at = datetime(2027, 1, 1, 6, 59, tzinfo=BANGKOK)
    value = uuid7_at(at)
    assert month_of(value) == date(2026, 12, 1)
    lower, upper = month_bounds(date(2026, 12, 1))
    assert lower <= value < upper
    assert month_start(at) == date(2026, 12, 1)


@pytest.mark.parametrize(
    ("month", "following"),
    [(date(2026, 12, 1), date(2027, 1, 1)), (date(2027, 1, 1), date(2027, 2, 1)), (date(2028, 2, 1), date(2028, 3, 1))],
)
def test_month_bounds_meet_at_the_month_boundary_and_at_year_ends(month: date, following: date) -> None:
    lower, upper = month_bounds(month)
    assert upper == month_lower_bound(following)
    first = datetime(month.year, month.month, 1, tzinfo=UTC)
    last = datetime(following.year, following.month, 1, tzinfo=UTC) - timedelta(milliseconds=1)
    for at in (first, last):
        assert lower <= uuid7_at(at) < upper
    assert uuid7_at(datetime(following.year, following.month, 1, tzinfo=UTC)) >= upper
    # The lower bound is the month's first instant with every other bit zero.
    assert timestamp_of(lower) == first and lower.int & ((1 << 80) - 1) == 0


def test_uuid_order_in_python_is_the_byte_order_postgres_compares() -> None:
    lower, upper = month_bounds(date(2026, 12, 1))
    assert lower.bytes < uuid7_at(datetime(2026, 12, 15, tzinfo=UTC)).bytes < upper.bytes


def test_months_add_across_years() -> None:
    assert add_months(date(2026, 12, 1), 1) == date(2027, 1, 1)
    assert add_months(date(2026, 12, 1), 3) == date(2027, 3, 1)
    assert add_months(date(2027, 1, 1), -1) == date(2026, 12, 1)


def test_partition_names() -> None:
    assert partition_name("passages", "meeting", date(2026, 12, 1)) == "passages_meeting_2026_12"
    assert default_partition_name("passage_revisions", "meeting") == "passage_revisions_meeting_default"


def test_naive_and_out_of_range_times_are_refused() -> None:
    with pytest.raises(ValueError):
        uuid7_at(datetime(2026, 12, 3))
    with pytest.raises(ValueError):
        uuid7_at(datetime(1969, 12, 31, tzinfo=UTC))
