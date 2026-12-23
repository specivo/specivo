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
from specivo.services import meeting_series_rule
from specivo.services.meeting_series_off_rule import can_delete, off_rule

pytestmark = pytest.mark.unit

BANGKOK = "Asia/Bangkok"
#: A Monday at 10:00 in Bangkok (03:00Z).
MONDAY = datetime(2027, 1, 4, 10, 0)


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
    assert off_rule(_rule(freq="weekly", byday=["MO"]), mondays) == []
    tuesday = Rule(
        meeting_series_rule.anchor(MONDAY + timedelta(days=1), BANGKOK),
        BANGKOK,
        _rule(freq="weekly", byday=["TU"]).recurrence,
    )
    assert [m.number for m in off_rule(tuesday, mondays)] == [0, 1, 2]


def test_a_meeting_moved_to_a_time_the_new_rule_has_fits_again() -> None:
    # Prepared for Monday, moved to the Tuesday after; the rule then moves to Tuesday.
    moved = _meeting(1, _at(0), _at(1))
    stays = _meeting(2, _at(7))
    tuesday = _rule(freq="weekly", byday=["TU"])
    assert [m.number for m in off_rule(tuesday, [moved, stays])] == [2]


def test_a_meeting_moved_while_its_occurrence_is_still_in_the_rule_is_not_flagged() -> None:
    # Moved by hand from Monday 10:00 to Wednesday 14:00; the rule still has Monday 10:00.
    moved = _meeting(1, _at(0), _at(2, hour=14))
    assert off_rule(_rule(freq="weekly", byday=["MO"]), [moved]) == []


def test_a_new_time_of_day_flags_the_meetings_at_the_old_time() -> None:
    at_ten = [_meeting(n, _at(7 * n)) for n in range(2)]
    eleven = Rule(
        meeting_series_rule.anchor(MONDAY.replace(hour=11), BANGKOK),
        BANGKOK,
        _rule(freq="weekly", byday=["MO"]).recurrence,
    )
    assert [m.number for m in off_rule(eleven, at_ten)] == [0, 1]


def test_a_meeting_past_the_rules_end_is_flagged() -> None:
    meetings = [_meeting(n, _at(7 * n)) for n in range(4)]
    two_times = _rule(freq="weekly", byday=["MO"], count=2)
    assert [m.number for m in off_rule(two_times, meetings)] == [2, 3]


def test_a_meeting_without_an_occurrence_is_checked_by_its_start() -> None:
    assert off_rule(_rule(freq="weekly", byday=["MO"]), [_meeting(1, None, _at(7))]) == []
    assert [m.number for m in off_rule(_rule(freq="weekly", byday=["MO"]), [_meeting(2, None, _at(8))])] == [2]


def test_no_candidates_no_expansion() -> None:
    assert off_rule(_rule(freq="weekly", byday=["MO"]), []) == []


def test_delete_is_offered_only_without_transcript_or_recording() -> None:
    plain = _meeting(1, _at(0))
    assert can_delete(plain)
    imported = _meeting(2, _at(0))
    imported.transcript_status = "imported"
    assert not can_delete(imported)
    recorded = _meeting(3, _at(0))
    recorded.media_attachment_id = 7
    assert not can_delete(recorded)
