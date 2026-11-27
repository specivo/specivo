"""Day groups of the notifications page: headings in the reader's timezone and language."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from babel.dates import format_date

from specivo.core.i18n import activate, get_locale
from specivo.services.notification_render import NotificationView
from specivo.web.partials.notifications import day_groups, day_label

pytestmark = [pytest.mark.unit]

# 2026-11-27 is a Friday. 18:30 UTC is already 01:30 on Saturday 28 November in Bangkok (UTC+7).
NOW = datetime(2026, 11, 27, 18, 30, tzinfo=UTC)


def _view(n: int, at: datetime) -> NotificationView:
    return NotificationView(
        id=n,
        kind="comment",
        reason="watching",
        kind_label="Comment",
        reason_label="You watch this",
        read_at=None,
        done_at=None,
        created_at=at,
        last_event_at=at,
        event_count=1,
        accessible=True,
        title=f"Row {n}",
    )


@pytest.fixture(autouse=True)
def _english():
    previous = get_locale()
    activate("en")
    yield
    activate(previous)


def test_labels_name_today_yesterday_the_weekday_then_the_date() -> None:
    today = NOW.date()
    assert day_label(today, today) == "Today"
    assert day_label(today + timedelta(days=1), today) == "Today"  # clock skew
    assert day_label(today - timedelta(days=1), today) == "Yesterday"
    assert day_label(today - timedelta(days=2), today) == "Wednesday"
    assert day_label(today - timedelta(days=6), today) == "Saturday"
    assert day_label(today - timedelta(days=7), today) == "Fri, Nov 20"
    assert day_label(datetime(2025, 12, 31).date(), today) == "Wed, Dec 31, 2025"


def test_groups_follow_the_reader_timezone_across_midnight() -> None:
    rows = [
        _view(1, datetime(2026, 11, 27, 18, 0, tzinfo=UTC)),  # Bangkok: Sat 01:00 -> Today
        _view(2, datetime(2026, 11, 27, 16, 30, tzinfo=UTC)),  # Bangkok: Fri 23:30 -> Yesterday
        _view(3, datetime(2026, 11, 27, 10, 0, tzinfo=UTC)),  # Bangkok: Fri 17:00 -> Yesterday
        _view(4, datetime(2026, 11, 25, 10, 0, tzinfo=UTC)),  # Bangkok: Wed -> weekday
    ]
    bangkok = day_groups(rows, "Asia/Bangkok", now=NOW)
    assert [(g.key, g.label, [v.id for v in g.items]) for g in bangkok] == [
        ("2026-11-28", "Today", [1]),
        ("2026-11-27", "Yesterday", [2, 3]),
        ("2026-11-25", "Wednesday", [4]),
    ]
    utc = day_groups(rows, "UTC", now=NOW)
    assert [(g.label, [v.id for v in g.items]) for g in utc] == [("Today", [1, 2, 3]), ("Wednesday", [4])]
    # An unknown timezone falls back to UTC.
    assert [g.label for g in day_groups(rows, "Nowhere/City", now=NOW)] == ["Today", "Wednesday"]


def test_headings_are_in_the_reader_language() -> None:
    activate("th")
    rows = [_view(1, NOW), _view(2, NOW - timedelta(days=3))]
    groups = day_groups(rows, "Asia/Bangkok", now=NOW)
    assert groups[0].label == "วันนี้"
    assert groups[1].key == "2026-11-25"
    assert groups[1].label == format_date(datetime(2026, 11, 25).date(), "EEEE", locale="th")
    assert groups[1].label != "Wednesday"
