"""What the calendar pages show: the URL state, the window it names, and the agenda grouped by day.

The pages (:mod:`specivo.web.pages.calendar`) keep their whole state in the
query string, so a link, a reload and the browser's Back give the same view:

- ``view``: ``agenda`` (the default), ``month`` or ``week``
  (:data:`VIEWS`; a view not in :data:`READY_VIEWS` falls back to the agenda);
- ``date``: the agenda's first day, or the day a month or week is shown
  around (the selected day of the grid); the reader's today when missing.
  Switching views keeps it;
- ``days`` (agenda only): how many days are shown, :data:`STEP_DAYS` (two
  weeks) by default; "Load more" adds two weeks up to :data:`MAX_DAYS`;
- ``kinds``: the kinds of items (repeated or comma-separated); unknown ones
  (and ``issue_span``, which the agenda does not use) are dropped, none (or all the
  defaults) means the service's defaults. :data:`NO_KINDS` (``kinds=none``) alone
  is an empty selection: the page shows nothing and asks to tick a kind. The
  filter form always sends it, so unticking every box is not read as no filter;
- ``assignee`` (project calendar): a login or ``me``.

Values out of range fall back to their defaults instead of failing: the page
is reached by links, and a stale link should still open a calendar.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from urllib.parse import urlencode

from specivo.core.i18n import recipient_timezone
from specivo.core.time_window import TimeWindow
from specivo.services.calendar_model import (
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MEETING,
    RECURRING,
    REQUEST,
    SPRINT,
    VERSION,
    CalendarItem,
    CalendarResult,
)
from specivo.services.calendar_service import (
    MAX_YEAR,
    MIN_YEAR,
    calendar_window,
    day_start,
    default_kinds,
    known_kinds,
)
from specivo.web.calendar_grid import month_matrix, week_start

VIEW_AGENDA = "agenda"
VIEW_MONTH = "month"
VIEW_WEEK = "week"
#: Every view of the switcher, in its order.
VIEWS = (VIEW_AGENDA, VIEW_MONTH, VIEW_WEEK)
#: The views that render; others would be shown disabled ("soon").
READY_VIEWS: frozenset[str] = frozenset({VIEW_AGENDA, VIEW_MONTH, VIEW_WEEK})
#: The views laid out as a grid of days (:mod:`specivo.web.calendar_grid`).
GRID_VIEWS: frozenset[str] = frozenset({VIEW_MONTH, VIEW_WEEK})

#: The most items a month or week grid reads (the agenda keeps the service's ``MAX_ITEMS``): with every
#: item drawn once and the lanes capped, this bounds the page. More are cut, and the page says so.
GRID_MAX_ITEMS = 500

#: The days one page shows, and what "Load more" adds.
STEP_DAYS = 14
#: The most days one page shows.
MAX_DAYS = 84
#: The kinds offered in the filter, in its order (the span is for the grids and feeds).
FILTER_KINDS = (MEETING, REQUEST, ISSUE_DUE, ISSUE_START, VERSION, SPRINT, RECURRING)
#: The ``kinds`` value of an empty selection; ignored next to a real kind (the form sends it with every submit).
NO_KINDS = "none"
#: The longest login or kinds text read from the URL.
_MAX_TEXT = 200


@dataclass(frozen=True, slots=True)
class CalendarState:
    """The view a calendar URL names (see the module docstring); defaults are left out of URLs."""

    view: str = VIEW_AGENDA
    start: date | None = None
    days: int = STEP_DAYS
    kinds: tuple[str, ...] = ()
    assignee: str = ""

    def pairs(self, **changes: object) -> list[tuple[str, str]]:
        """The query parameters of this state with *changes* applied, defaults left out."""
        state = replace(self, **changes)  # type: ignore[arg-type]
        out: list[tuple[str, str]] = []
        if state.view != VIEW_AGENDA:
            out.append(("view", state.view))
        if state.start is not None:
            out.append(("date", state.start.isoformat()))
        if state.days != STEP_DAYS:
            out.append(("days", str(state.days)))
        out += [("kinds", kind) for kind in state.kinds]
        if state.assignee:
            out.append(("assignee", state.assignee))
        return out

    def url(self, path: str, **changes: object) -> str:
        """*path* with this state's query (and *changes*)."""
        query = urlencode(self.pairs(**changes))
        return f"{path}?{query}" if query else path

    def shows(self, kind: str) -> bool:
        """Whether the kinds filter ticks *kind* (all of them when no filter is set, none for an empty selection)."""
        return not self.kinds or kind in self.kinds

    @property
    def no_kinds(self) -> bool:
        """Whether every kind was unticked (``kinds=none``): there is nothing to read."""
        return self.kinds == (NO_KINDS,)


def _date(text: str) -> date | None:
    try:
        value = date.fromisoformat(text.strip()[:10])
    except ValueError:
        return None
    # A margin inside the service's years, so the window and the pager links stay in range.
    return value if MIN_YEAR < value.year < MAX_YEAR else None


def _days(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        return STEP_DAYS
    return value if 1 <= value <= MAX_DAYS else STEP_DAYS


def _kinds(values: Iterable[str]) -> tuple[str, ...]:
    known = known_kinds()
    wanted = {part.strip().lower() for text in values for part in text[:_MAX_TEXT].split(",") if part.strip()}
    # The span is for grids and feeds: the agenda lists a start and a due item instead.
    picked = (wanted & known) - {ISSUE_SPAN}
    if not picked and NO_KINDS in wanted:
        return (NO_KINDS,)
    if picked == default_kinds():
        return ()  # every default ticked: the same view as no filter, and the same URL
    ordered = [kind for kind in FILTER_KINDS if kind in picked]
    return tuple(ordered + sorted(picked - set(ordered)))


def parse_state(
    *,
    view: str = "",
    start: str = "",
    days: str = "",
    kinds: Iterable[str] = (),
    assignee: str = "",
    project: bool = False,
) -> CalendarState:
    """The state of a calendar URL; anything unknown or out of range takes its default.

    *assignee* is read on a project calendar only (*project*); *days* on the agenda only.
    """
    wanted_view = view.strip().lower()
    picked = wanted_view if wanted_view in READY_VIEWS else VIEW_AGENDA
    return CalendarState(
        view=picked,
        start=_date(start) if start else None,
        days=_days(days) if days and picked == VIEW_AGENDA else STEP_DAYS,
        kinds=_kinds(kinds),
        assignee=assignee.strip()[:_MAX_TEXT] if project else "",
    )


@dataclass(frozen=True, slots=True)
class Period:
    """The days a page shows in the reader's calendar: ``first`` to ``last``, and their today.

    ``anchor`` is the day the URL names (or today): the month or week shown is
    the one around it, and it is the grids' selected day.
    """

    first: date
    days: int
    today: date
    anchor: date | None = None

    @property
    def selected(self) -> date:
        return self.anchor or self.first

    @property
    def last(self) -> date:
        return self.first + timedelta(days=self.days - 1)

    @property
    def tomorrow(self) -> date:
        return self.today + timedelta(days=1)

    @property
    def after(self) -> date:
        return self.first + timedelta(days=self.days)

    def window(self, timezone: str | None) -> TimeWindow:
        """The service's window for these days in *timezone* (``until`` exclusive)."""
        zone = recipient_timezone(timezone)
        return TimeWindow(since=day_start(self.first, zone), until=day_start(self.after, zone))


def period_of(state: CalendarState, timezone: str | None, first_weekday: int = 0) -> Period:
    """The days *state* shows for a reader in *timezone* whose weeks start on *first_weekday* (Monday 0).

    Agenda: from ``date`` (or their today) on, ``days`` long. Month: the
    weeks that hold ``date``'s month. Week: the week that holds ``date``.
    """
    today = calendar_window(None, timezone).today
    anchor = state.start or today
    if state.view == VIEW_MONTH:
        rows = month_matrix(anchor.year, anchor.month, first_weekday)
        return Period(first=rows[0][0], days=7 * len(rows), today=today, anchor=anchor)
    if state.view == VIEW_WEEK:
        return Period(first=week_start(anchor, first_weekday), days=7, today=today, anchor=anchor)
    return Period(first=anchor, days=state.days, today=today, anchor=anchor)


@dataclass(frozen=True, slots=True)
class PagerLinks:
    """The URLs of the toolbar and of "Load more" ("" when there is none)."""

    previous: str
    next: str
    today: str
    more: str
    #: The first day "Load more" adds (its heading takes the focus after the swap).
    more_from: date | None
    #: The week's one-day pager (phones): the day before and after the selected day.
    previous_day: str = ""
    next_day: str = ""


def _month_shift(day: date, months: int) -> date:
    """The first day of the month *months* away from *day*'s."""
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def pager_links(state: CalendarState, period: Period, path: str) -> PagerLinks:
    """The toolbar's links for *state*'s view (see :func:`_agenda_links` and the grid views below).

    Month: previous and next go to the first day of the month before and
    after. Week: by seven days, keeping the weekday; the one-day pager by one
    day. Today drops the date. Only the agenda has "Load more".
    """
    selected = period.selected
    if state.view == VIEW_MONTH:
        return PagerLinks(
            previous=state.url(path, start=_month_shift(selected, -1)),
            next=state.url(path, start=_month_shift(selected, 1)),
            today=state.url(path, start=None),
            more="",
            more_from=None,
        )
    if state.view == VIEW_WEEK:
        week, day = timedelta(days=7), timedelta(days=1)
        return PagerLinks(
            previous=state.url(path, start=selected - week),
            next=state.url(path, start=selected + week),
            today=state.url(path, start=None),
            more="",
            more_from=None,
            previous_day=state.url(path, start=selected - day),
            next_day=state.url(path, start=selected + day),
        )
    return _agenda_links(state, period, path)


def _agenda_links(state: CalendarState, period: Period, path: str) -> PagerLinks:
    """Previous and next move by the days shown; Today drops the date; "Load more" adds two weeks."""
    step = timedelta(days=period.days)
    wider = min(period.days + STEP_DAYS, MAX_DAYS)
    can_widen = wider > period.days
    return PagerLinks(
        previous=state.url(path, start=period.first - step),
        next=state.url(path, start=period.first + step),
        today=state.url(path, start=None),
        more=state.url(path, start=state.start, days=wider) if can_widen else "",
        more_from=period.after if can_widen else None,
    )


@dataclass(slots=True)
class AgendaDay:
    """One day of the agenda with its items, in the service's order (timed first, then all-day)."""

    day: date
    items: list[CalendarItem] = field(default_factory=list)


def agenda_days(result: CalendarResult) -> list[AgendaDay]:
    """The days of *result* that have items, in order."""
    return [AgendaDay(day, items) for day, items in result.by_day()]
