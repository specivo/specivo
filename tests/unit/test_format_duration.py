"""``format_duration``: measured durations as people read them (``specivo/core/i18n.py``)."""

from __future__ import annotations

import pytest

from specivo.core.i18n import format_duration

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "0 min"),
        (20, "< 1 min"),
        (30, "1 min"),
        (59 * 60, "59 min"),
        (3600, "1 h"),
        (3600 + 12 * 60, "1 h 12 min"),
        (2 * 3600 + 59 * 60 + 40, "3 h"),
        (10 * 3600 - 31, "9 h 59 min"),
        (10 * 3600, "10.0 h"),
        (12 * 3600 + 30 * 60, "12.5 h"),
        (1234 * 3600, "1,234.0 h"),
        (-5, "0 min"),
    ],
)
def test_english(seconds: int, text: str) -> None:
    assert format_duration(seconds, locale="en") == text


def test_decimal_hours_follow_the_locale() -> None:
    assert format_duration(12 * 3600 + 30 * 60, locale="th") == "12.5 h"
    assert format_duration(12 * 3600 + 30 * 60, locale="de") == "12,5 h"
