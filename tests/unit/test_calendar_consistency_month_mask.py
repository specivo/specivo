"""The month reader of the calendar E2E and its ``mask`` agree whatever day the server's today is.

The E2E dates are offsets from the server's today and the clock cannot be frozen there, so this test pins
"today" to every day of a leap and a common year, builds the day lists a month grid would hold (dimmed days of
the months around included, weeks starting on Monday or on Sunday) and checks the reader against the mask.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from specivo.web.calendar_grid import month_matrix
from tests.e2e.test_calendar_consistency import (
    AFTER_OFFSETS,
    BEFORE_OFFSETS,
    _dates,
    _fold,
    mask,
    month_rows,
)

pytestmark = pytest.mark.unit

REFS = {name: f"ACME-{n}" for n, name in enumerate(BEFORE_OFFSETS, start=1)}


def _day_lists(expected: dict, grid: tuple[date, date]) -> list[tuple[str, str, date]]:
    """What the grid lists per day: a span item on each day of a bar, a due item for a due date alone."""
    lists: list[tuple[str, str, date]] = []
    for name, (start, due) in expected.items():
        if start and due:
            lists += [
                (REFS[name], "issue_span", start + timedelta(days=n))
                for n in range((due - start).days + 1)
                if grid[0] <= start + timedelta(days=n) <= grid[1]
            ]
        elif due and grid[0] <= due <= grid[1]:
            lists.append((REFS[name], "issue_due", due))
    return lists


def _todays() -> list[date]:
    return [date(2024, 1, 1) + timedelta(days=n) for n in range(731)]


@pytest.mark.parametrize("first_weekday", [0, 6], ids=["monday", "sunday"])
@pytest.mark.parametrize("offsets", [BEFORE_OFFSETS, AFTER_OFFSETS], ids=["before", "after"])
def test_month_reader_tells_what_the_mask_expects_on_every_day(first_weekday: int, offsets: dict) -> None:
    bad = []
    for today in _todays():
        anchor = today + timedelta(days=13)
        rows = month_matrix(anchor.year, anchor.month, first_weekday)
        grid = (rows[0][0], rows[-1][-1])
        expected = _dates(offsets, today)
        got = _fold(month_rows(_day_lists(expected, grid), grid), REFS)
        if got != mask(expected, *grid):
            bad.append(today)
    assert bad == []


def test_a_bar_starting_on_the_last_grid_day_is_not_read() -> None:
    """The case that failed on 9 December 2026: the grid ends on 2 January and the bar starts there."""
    grid = (date(2026, 11, 29), date(2027, 1, 2))
    lists = [("ACME-1", "issue_span", date(2027, 1, 2))]
    assert month_rows(lists, grid) == []
