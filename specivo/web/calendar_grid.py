"""The month and week grids of the calendar pages: which days they show and where each item sits.

Pure layout, no database: :mod:`specivo.web.pages.calendar` reads the items
(:class:`~specivo.services.calendar_model.CalendarResult`) and this module
lays them out for ``pages/calendar/_month.html`` and ``_week.html``.

- **Days.** A month is the weeks that hold its days, from the reader's first
  weekday (:func:`month_matrix`: four to six rows, the days of the months
  around it dimmed); a week is seven days from that weekday
  (:func:`week_start`).
- **Rows and lanes.** Each week row stacks its all-day items in lanes: an
  item that covers several days (a sprint, an issue's start-to-due span)
  keeps one lane across the row, so its cells draw one bar; a span that
  crosses into the next row starts a new bar there. Lanes are filled first
  fit, earliest start and longest item first. A month shows
  :data:`MONTH_LANES` lanes and a week :data:`WEEK_LANES`; the rest of each
  day is counted as "+N more", whose list the page loads on demand. So a
  page draws at most that many bars per day however many items overlap.
- **Timed items** (meetings, later) sit in the all-day lanes of the month on
  their start day, and in the week's hour grid (:class:`TimedBlock`), which
  is only drawn when the week has one.
- **Spans in place of start and due.** When the issue kinds include both
  start and due dates, the grids also read ``issue_span`` and draw an issue
  that starts and is due on different days as one bar, instead of a start
  item and a due item (:func:`grid_items`).

An all-day item is a date, not an instant, so it lands on the same day for
every reader whatever their time zone.
"""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo

from specivo.services.calendar_model import ISSUE_DUE, ISSUE_SPAN, ISSUE_START, CalendarItem

#: The lanes a month cell shows before "+N more".
MONTH_LANES = 3
#: The lanes a week column shows before "+N more".
WEEK_LANES = 12
#: Minutes in one row of the hour grid.
SLOT_MINUTES = 30
_DAY_MINUTES = 24 * 60


def week_start(day: date, first_weekday: int) -> date:
    """The first day of the week *day* is in, for weeks that start on *first_weekday* (Monday 0)."""
    return day - timedelta(days=(day.weekday() - first_weekday) % 7)


def week_days(day: date, first_weekday: int) -> list[date]:
    """The seven days of *day*'s week."""
    first = week_start(day, first_weekday)
    return [first + timedelta(days=offset) for offset in range(7)]


def month_matrix(year: int, month: int, first_weekday: int) -> list[list[date]]:
    """The weeks that show *month*: rows of seven days, with the days of the months before and after."""
    first = week_start(date(year, month, 1), first_weekday)
    last = date(year, month, monthrange(year, month)[1])
    rows: list[list[date]] = []
    while first <= last:
        rows.append([first + timedelta(days=offset) for offset in range(7)])
        first += timedelta(days=7)
    return rows


def wanted_kinds(kinds: Iterable[str]) -> tuple[str, ...]:
    """The kinds a grid reads for the asked *kinds*: plus ``issue_span`` when start and due dates are both shown."""
    asked = tuple(kinds)
    if ISSUE_START in asked and ISSUE_DUE in asked and ISSUE_SPAN not in asked:
        return (*asked, ISSUE_SPAN)
    return asked


def _spans_days(item: CalendarItem) -> bool:
    """Whether *item* is an issue span that ends after it starts (a due date before the start does not count)."""
    return item.kind == ISSUE_SPAN and isinstance(item.end, date) and item.end > item.start


def grid_items(items: Iterable[CalendarItem]) -> list[CalendarItem]:
    """*items* with each multi-day issue span in place of that issue's start and due items.

    A span of one day (start and due the same) is dropped: the due item says it. So is a span whose
    due date is before its start (old or imported data): the start and due items stay on their days.
    """
    listed = list(items)
    spanned = {item.source_id for item in listed if _spans_days(item)}

    def keep(item: CalendarItem) -> bool:
        if item.kind == ISSUE_SPAN:
            return item.source_id in spanned
        return not (item.kind in (ISSUE_START, ISSUE_DUE) and item.source_id in spanned)

    return [item for item in listed if keep(item)]


def item_days(item: CalendarItem, zone: tzinfo) -> tuple[date, date]:
    """The first and last day *item* covers: its dates when all-day, its start day in *zone* when timed."""
    first = item.first_day(zone)
    if not item.all_day or item.end is None or isinstance(item.end, datetime):
        return first, first
    return first, max(item.end, first)


@dataclass(frozen=True, slots=True)
class Slot:
    """One lane of one day: the part of an item's bar that falls on that day.

    ``head`` marks the first cell of the bar in its row (it carries the title,
    ``span`` days wide); ``starts`` and ``ends`` say whether the item really
    starts or ends on this day, or goes on beyond the row.
    """

    item: CalendarItem
    head: bool
    span: int
    starts: bool
    ends: bool


@dataclass(frozen=True, slots=True)
class TimedBlock:
    """A timed item in the week's hour grid: rows from ``row`` (1-based, in the grid's hours), ``rows`` tall.

    ``lane`` of ``lanes`` splits the day's width between items that overlap.
    """

    item: CalendarItem
    row: int
    rows: int
    lane: int = 0
    lanes: int = 1


@dataclass(slots=True)
class GridDay:
    """One cell: its day, every item on it (service order), the lanes shown, and how many items they leave out."""

    day: date
    items: list[CalendarItem] = field(default_factory=list)
    slots: list[Slot | None] = field(default_factory=list)
    more: int = 0
    in_month: bool = True
    timed: list[TimedBlock] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.items)


@dataclass(slots=True)
class GridRow:
    """One week of a grid: seven cells."""

    days: list[GridDay]


@dataclass(frozen=True, slots=True)
class _Run:
    """An item's run of days inside one row: its columns ``first..last`` and its order in the service's list."""

    item: CalendarItem
    first: int
    last: int
    starts: bool
    ends: bool
    order: int


def _runs(days: Sequence[date], entries: Sequence[tuple[CalendarItem, date, date]]) -> list[_Run]:
    row_first, row_last = days[0], days[-1]
    runs: list[_Run] = []
    for order, (item, first, last) in enumerate(entries):
        if last < row_first or first > row_last:
            continue
        lo, hi = max(first, row_first), min(last, row_last)
        cols = (lo - row_first).days, (hi - row_first).days
        runs.append(_Run(item, *cols, starts=first >= row_first, ends=last <= row_last, order=order))
    return runs


def _lanes(runs: list[_Run]) -> list[list[_Run]]:
    """First fit: earliest first, longest first; each lane holds runs that do not overlap."""
    lanes: list[list[_Run]] = []
    for run in sorted(runs, key=lambda r: (r.first, -(r.last - r.first), r.order)):
        for lane in lanes:
            if lane[-1].last < run.first:
                lane.append(run)
                break
        else:
            lanes.append([run])
    return lanes


def layout_row(
    days: Sequence[date],
    entries: Sequence[tuple[CalendarItem, date, date]],
    max_lanes: int | None = None,
    *,
    month: int | None = None,
) -> GridRow:
    """Lay *entries* (item, first day, last day; in the service's order) out over the row *days*.

    At most *max_lanes* lanes are shown (all when None); *month* dims the days of other months.
    """
    runs = _runs(days, entries)
    lanes = _lanes(runs)
    shown = len(lanes) if max_lanes is None else min(len(lanes), max_lanes)
    cells = [GridDay(day, in_month=month is None or day.month == month) for day in days]
    for run in sorted(runs, key=lambda r: r.order):
        for col in range(run.first, run.last + 1):
            cells[col].items.append(run.item)
    for col, cell in enumerate(cells):
        cell.slots = [_slot_at(lane, col) for lane in lanes[:shown]]
        cell.more = cell.count - sum(1 for slot in cell.slots if slot is not None)
    return GridRow(cells)


def _slot_at(lane: list[_Run], col: int) -> Slot | None:
    for run in lane:
        if run.first <= col <= run.last:
            return Slot(
                run.item,
                head=col == run.first,
                span=run.last - col + 1,
                starts=run.starts and col == run.first,
                ends=run.ends and col == run.last,
            )
    return None


def _entries(items: Iterable[CalendarItem], zone: tzinfo, *, timed: bool) -> list[tuple[CalendarItem, date, date]]:
    """The items that go in the lanes, with their days; timed ones only when *timed*."""
    return [(item, *item_days(item, zone)) for item in items if timed or item.all_day]


def build_month(
    items: Iterable[CalendarItem], zone: tzinfo, anchor: date, first_weekday: int, max_lanes: int = MONTH_LANES
) -> list[GridRow]:
    """The rows of *anchor*'s month with *items* laid out (timed items on their start day)."""
    entries = _entries(grid_items(items), zone, timed=True)
    return [
        layout_row(week, entries, max_lanes, month=anchor.month)
        for week in month_matrix(anchor.year, anchor.month, first_weekday)
    ]


@dataclass(slots=True)
class WeekGrid:
    """A week: its row of all-day lanes, and the hour grid of its timed items (``hours`` empty when none)."""

    row: GridRow
    hours: list[int] = field(default_factory=list)

    @property
    def timed(self) -> bool:
        return bool(self.hours)

    @property
    def slots(self) -> int:
        """Rows of the hour grid."""
        return len(self.hours) * 60 // SLOT_MINUTES


def build_week(
    items: Iterable[CalendarItem], zone: tzinfo, anchor: date, first_weekday: int, max_lanes: int = WEEK_LANES
) -> WeekGrid:
    """*anchor*'s week: all-day items in lanes (at most *max_lanes*, then "+N more"), timed ones in an hour grid."""
    listed = grid_items(items)
    row = layout_row(week_days(anchor, first_weekday), _entries(listed, zone, timed=False), max_lanes)
    timed = [item for item in listed if not item.all_day]
    return WeekGrid(row, _hour_grid(row, timed, zone) if timed else [])


_Minutes = tuple[int, int, CalendarItem]


def _timed_by_day(days: Iterable[date], timed: list[CalendarItem], zone: tzinfo) -> dict[date, list[_Minutes]]:
    """Each day's timed items with their minutes on it (an item belongs to the day it starts on).

    An item that started before the first day (and runs into it) goes on the first day, from midnight.
    """
    out: dict[date, list[_Minutes]] = {day: [] for day in days}
    first = min(out)
    for item in timed:
        day = item.first_day(zone)
        if day < first and _ends_after(item, first, zone):
            day = first
        if day in out:
            out[day].append(_minutes(item, day, zone))
    return out


def _hour_grid(row: GridRow, timed: list[CalendarItem], zone: tzinfo) -> list[int]:
    """Place *timed* in the cells of *row* (blocks, and in each day's list); the hours the grid shows."""
    spans = _timed_by_day((cell.day for cell in row.days), timed, zone)
    found = [entry for entries in spans.values() for entry in entries]
    if not found:
        return []
    first_hour = min(lo for lo, _hi, _item in found) // 60
    last_hour = -(-max(hi for _lo, hi, _item in found) // 60)
    for cell in row.days:
        cell.timed = _blocks(spans[cell.day], first_hour)
        cell.items = sorted(cell.items + [item for _lo, _hi, item in spans[cell.day]], key=_day_order)
    return list(range(first_hour, max(last_hour, first_hour + 1)))


def _ends_after(item: CalendarItem, day: date, zone: tzinfo) -> bool:
    """Whether timed *item* is still running at the start of *day* in *zone*."""
    return isinstance(item.end, datetime) and item.end > datetime.combine(day, time.min, tzinfo=zone)


def _day_order(item: CalendarItem) -> tuple[int, float]:
    at = item.start if isinstance(item.start, datetime) else None
    return (0, at.timestamp()) if at is not None and not item.all_day else (1, 0.0)


def _minutes(item: CalendarItem, day: date, zone: tzinfo) -> _Minutes:
    """*item*'s minutes on *day* in *zone*, from its start to its end (cut at midnight; 30 minutes when no end)."""
    midnight = datetime.combine(day, time.min, tzinfo=zone)
    start = item.start if isinstance(item.start, datetime) else midnight
    end = item.end if isinstance(item.end, datetime) else start + timedelta(minutes=SLOT_MINUTES)
    # Wall-clock minutes; at least a quarter of an hour, and never past midnight (no "24:00" row).
    shortest = SLOT_MINUTES // 2
    lo = min(max(0, int((start.astimezone(zone) - midnight).total_seconds() // 60)), _DAY_MINUTES - shortest)
    hi = min(_DAY_MINUTES, int((end.astimezone(zone) - midnight).total_seconds() // 60))
    return lo, max(hi, lo + shortest), item


def _blocks(found: list[_Minutes], first_hour: int) -> list[TimedBlock]:
    """The blocks of one day; items that overlap share the width (first fit, the day's widest overlap)."""
    ordered = sorted(found, key=lambda entry: (entry[0], -entry[1]))
    lane_ends: list[int] = []
    placed: list[tuple[int, int, int, CalendarItem]] = []
    for lo, hi, item in ordered:
        lane = next((index for index, end in enumerate(lane_ends) if end <= lo), len(lane_ends))
        if lane == len(lane_ends):
            lane_ends.append(hi)
        else:
            lane_ends[lane] = hi
        placed.append((lo, hi, lane, item))
    offset = first_hour * 60
    return [
        TimedBlock(
            item,
            row=(lo - offset) // SLOT_MINUTES + 1,
            rows=max(1, -(-(hi - lo) // SLOT_MINUTES)),
            lane=lane,
            lanes=len(lane_ends),
        )
        for lo, hi, lane, item in placed
    ]


@dataclass(frozen=True, slots=True)
class WeekdayName:
    """A column heading: the weekday's full, short and one-letter names in the active language."""

    wide: str
    short: str
    narrow: str


def weekday_names(first_weekday: int, locale: str) -> list[WeekdayName]:
    """The seven column headings from *first_weekday* in *locale* (English when Babel does not know it)."""
    from babel.core import UnknownLocaleError
    from babel.dates import get_day_names

    try:
        names = [get_day_names(width, locale=locale) for width in ("wide", "abbreviated", "narrow")]
    except UnknownLocaleError, ValueError:
        names = [get_day_names(width, locale="en") for width in ("wide", "abbreviated", "narrow")]
    order = [(first_weekday + offset) % 7 for offset in range(7)]
    return [WeekdayName(names[0][day], names[1][day], names[2][day]) for day in order]
