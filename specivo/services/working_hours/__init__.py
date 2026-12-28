"""Working hours: when a team works, and time counted in those hours only.

Plain Python: no database, no ORM (an import contract in ``pyproject.toml``
keeps it so). A :class:`WorkCalendar` has the same hours on each of its
weekdays, in its own time zone, and none on holidays.

The hours are what a clock on the wall shows; the time counted is what
really passes. So on the day the clocks change a shift over the change is an
hour shorter or longer, and every other day is as long as ever.
"""

from __future__ import annotations

from specivo.services.working_hours.calendar import (
    DAY_MINUTES,
    WorkCalendar,
    add_working_hours,
    working_hours_between,
)

__all__ = ["DAY_MINUTES", "WorkCalendar", "add_working_hours", "working_hours_between"]
