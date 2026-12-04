"""A meeting series' rule on the shared recurrence engine: the adapter, time zones and validation.

No database. The occurrences are compared with what
``recurrence.expand_occurrences`` gives for the same spec, so the series adds
no recurrence maths of its own; the time-zone cases are in ``Asia/Bangkok``
(no daylight saving) and ``Europe/Berlin`` (a change in March and October).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from specivo.core.exceptions import ValidationError
from specivo.schemas.meeting_series import SeriesRecurrence
from specivo.services import meeting_series_rule
from specivo.services.recurrence import RecurrenceSpec, expand_occurrences

pytestmark = pytest.mark.unit


@dataclass
class Rule:
    dtstart: datetime
    timezone: str
    recurrence: dict[str, Any] = field(default_factory=dict)


def _rule(zone: str, local: datetime, **parts: Any) -> Rule:
    stored = meeting_series_rule.stored(SeriesRecurrence(**parts), zone)
    return Rule(meeting_series_rule.anchor(local, zone), zone, stored)


def test_weekly_monday_in_bangkok_is_three_utc() -> None:
    rule = _rule("Asia/Bangkok", datetime(2026, 12, 7, 10, 0), freq="weekly", byday=["MO"])
    found = meeting_series_rule.expand(
        rule, datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    )
    assert found == [datetime(2026, 12, d, 3, 0, tzinfo=UTC) for d in (7, 14, 21, 28)]
    assert all(at.weekday() == 0 for at in found)


def test_berlin_keeps_ten_local_across_the_change() -> None:
    rule = _rule("Europe/Berlin", datetime(2027, 3, 1, 10, 0), freq="weekly", byday=["MO"])
    found = meeting_series_rule.expand(rule, datetime(2027, 3, 1, tzinfo=UTC), datetime(2027, 4, 6, tzinfo=UTC))
    # Daylight saving starts on Sunday 2027-03-28: 09:00Z before, 08:00Z from the Monday after.
    assert found[:4] == [datetime(2027, 3, d, 9, 0, tzinfo=UTC) for d in (1, 8, 15, 22)]
    assert found[4:] == [datetime(2027, 3, 29, 8, 0, tzinfo=UTC), datetime(2027, 4, 5, 8, 0, tzinfo=UTC)]
    berlin = ZoneInfo("Europe/Berlin")
    assert {at.astimezone(berlin).hour for at in found} == {10}


@pytest.mark.parametrize(
    "parts",
    [
        {"freq": "weekly", "byday": ["MO", "TH"]},
        {"freq": "weekly", "interval": 2, "byday": ["TU"]},
        {"freq": "monthly", "byday": ["1MO"]},
        {"freq": "monthly", "bymonthday": [15]},
        {"freq": "daily", "count": 5},
        {"freq": "weekly", "byday": ["FR"], "until": datetime(2027, 1, 22, 23, 0)},
        {"freq": "monthly", "byday": ["MO", "TU", "WE", "TH", "FR"], "bysetpos": [-1]},
    ],
)
def test_occurrences_are_the_engines(parts: dict[str, Any]) -> None:
    zone = "Asia/Bangkok"
    rule = _rule(zone, datetime(2026, 12, 7, 10, 0), **parts)
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 6, 1, tzinfo=UTC)
    until = parts.get("until")
    direct = RecurrenceSpec(
        freq=parts["freq"],
        dtstart=datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo(zone)),
        timezone=zone,
        interval=parts.get("interval", 1),
        byday=parts.get("byday"),
        bymonthday=parts.get("bymonthday"),
        bysetpos=parts.get("bysetpos"),
        count=parts.get("count"),
        until=until.replace(tzinfo=ZoneInfo(zone)) if until is not None else None,
    )
    assert meeting_series_rule.expand(rule, start, end) == expand_occurrences(direct, start, end)
    assert meeting_series_rule.expand(rule, start, end)


def test_count_and_until_end_the_series() -> None:
    counted = _rule("Asia/Bangkok", datetime(2026, 12, 7, 10, 0), freq="weekly", byday=["MO"], count=3)
    found = meeting_series_rule.expand(counted, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 12, 1, tzinfo=UTC))
    assert len(found) == 3
    until = _rule(
        "Asia/Bangkok", datetime(2026, 12, 7, 10, 0), freq="weekly", byday=["MO"], until=datetime(2026, 12, 21, 10, 0)
    )
    found = meeting_series_rule.expand(until, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 12, 1, tzinfo=UTC))
    assert found[-1] == datetime(2026, 12, 21, 3, 0, tzinfo=UTC)


def test_stored_rule_drops_empty_parts_and_anchors_until_locally() -> None:
    stored = meeting_series_rule.stored(
        SeriesRecurrence(freq="weekly", byday=["mo"], until=datetime(2027, 1, 4, 10, 0)), "Asia/Bangkok"
    )
    assert stored == {"freq": "weekly", "interval": 1, "byday": ["MO"], "until": "2027-01-04T10:00:00+07:00"}


def test_is_occurrence() -> None:
    rule = _rule("Asia/Bangkok", datetime(2026, 12, 7, 10, 0), freq="weekly", byday=["MO"])
    assert meeting_series_rule.is_occurrence(rule, datetime(2026, 12, 14, 3, 0, tzinfo=UTC))
    assert not meeting_series_rule.is_occurrence(rule, datetime(2026, 12, 14, 4, 0, tzinfo=UTC))
    assert not meeting_series_rule.is_occurrence(rule, datetime(2026, 12, 15, 3, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    ("parts", "reason"),
    [
        ({"freq": "weekly", "byday": ["XX"]}, "invalid byday weekday code"),
        ({"freq": "monthly", "bysetpos": [1]}, "bysetpos requires"),
    ],
)
def test_incoherent_rule_is_422_with_the_engines_message(parts: dict[str, Any], reason: str) -> None:
    rule = _rule("Asia/Bangkok", datetime(2026, 12, 7, 10, 0), **parts)
    with pytest.raises(ValidationError) as caught:
        meeting_series_rule.check(rule)
    assert caught.value.status_code == 422
    assert caught.value.field == "recurrence"
    assert reason in caught.value.message


def test_a_valid_rule_passes_the_check() -> None:
    meeting_series_rule.check(_rule("Asia/Bangkok", datetime(2026, 12, 7, 10, 0), freq="daily"))


def test_count_and_until_together_are_refused_by_the_schema() -> None:
    with pytest.raises(ValueError, match="count or until"):
        SeriesRecurrence(freq="daily", count=2, until=datetime.now(UTC) + timedelta(days=3))
