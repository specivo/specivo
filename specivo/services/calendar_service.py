"""Calendar items: one answer to "what is scheduled between two dates" for a person or a project.

:meth:`CalendarService.items` feeds the agenda (REST ``GET /api/v1/agenda/``
and MCP ``specivo_agenda``) and, later, the calendar pages, the ICS feeds and
the timeline. It takes:

- **scope**: ``me`` (the reader's assigned issues, versions and sprints of
  those projects, patterns assigned to them), ``project:KEY`` (everything of
  the project the reader may see) or ``user:<login>`` (as ``me`` for another
  person, limited to what the reader may see). An unknown project or person
  and one the reader may not see answer the same 404.
- **window**: the shared time window (:mod:`specivo.core.time_window`):
  ``since`` and ``until`` read in the reader's time zone (``users.timezone``),
  ``until`` exclusive, so ``since=2026-12-01&until=2026-12-07`` is that
  whole week. Without bounds: today and the next seven days. At most 366 of
  the reader's days (422 beyond).
- **kinds**: any of :func:`known_kinds` (422 for another); by default every
  kind but ``issue_span``.
- **assignee** (``project:KEY`` only, 422 ``assignee`` otherwise): one
  person's issues and recurring patterns, by login or ``me``; versions and
  sprints stay. A person the reader may not list answers the same 404 as an
  unknown login (``visible_users_clause``).

Items come from **providers**, one per group of kinds (issues; versions and
sprints; recurring patterns; meetings and the occurrences of meeting series,
:mod:`specivo.services.calendar_meetings`). Each filters for the reader in SQL before it
limits, so hidden items are never counted. The answer holds at most 2,000
items, earliest first, with ``truncated`` when there were more, and the open
issues due before the window (``overdue``, at most 200).

**Adding a kind** (requests, later): write a provider (an object with
``kinds`` and ``async items(query) -> list[CalendarItem]``, see
:class:`~specivo.services.calendar_model.CalendarProvider`) and call
:func:`register_provider` when its module is imported. Its items are sorted,
capped and served by every surface with no other change. A timed item sets
``all_day=False``, aware ``start``/``end`` and its ``timezone``.

"Today" (for ``overdue``, the default window and future occurrences) is in
the reader's time zone; tests pass ``now``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import recipient_timezone
from specivo.core.time_window import SINCE, UNTIL, TimeWindow
from specivo.models.user import User
from specivo.services.calendar_access import listed_assignee, parse_scope, resolve_scope
from specivo.services.calendar_issues import IssueItems, overdue_items
from specivo.services.calendar_meetings import MeetingItems
from specivo.services.calendar_model import (
    DEFAULT_DAYS_AHEAD,
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MAX_ITEMS,
    MAX_KINDS,
    MAX_WINDOW_DAYS,
    MEETING,
    RECURRING,
    REQUEST,
    SCOPE_ME,
    SPRINT,
    VERSION,
    CalendarItem,
    CalendarProvider,
    CalendarQuery,
    CalendarResult,
    CalendarScope,
    CalendarWindow,
    ResolvedScope,
)
from specivo.services.calendar_plans import PlanItems
from specivo.services.calendar_recurring import RecurringItems
from specivo.services.calendar_requests import RequestItems

#: Kinds left out unless asked for: a span repeats what ``issue_start`` and ``issue_due`` list.
OPT_IN_KINDS = frozenset({ISSUE_SPAN})

#: The order of kinds within one day (timed items come first, by time).
_KIND_ORDER = {MEETING: 0, ISSUE_DUE: 1, ISSUE_START: 2, ISSUE_SPAN: 3, VERSION: 4, SPRINT: 5, RECURRING: 6, REQUEST: 7}

_PROVIDERS: list[CalendarProvider] = [IssueItems(), PlanItems(), RecurringItems(), MeetingItems(), RequestItems()]


def utc_now() -> datetime:
    """The current instant; the one clock of the calendar (tests replace it)."""
    return datetime.now(UTC)


def register_provider(provider: CalendarProvider) -> None:
    """Add a source of items; its kinds must be new (``ValueError`` otherwise)."""
    taken = known_kinds() & provider.kinds
    if taken:
        raise ValueError(f"Calendar kinds already provided: {sorted(taken)}")
    _PROVIDERS.append(provider)


def known_kinds() -> frozenset[str]:
    """Every kind some provider answers."""
    return frozenset().union(*(provider.kinds for provider in _PROVIDERS))


def default_kinds() -> frozenset[str]:
    """The kinds read when none are asked for."""
    return known_kinds() - OPT_IN_KINDS


def parse_kinds(kinds: Iterable[str] | str | None) -> frozenset[str]:
    """The kinds asked for (comma-separated texts are split); the defaults when none.

    422 (``kinds``) for an unknown kind or more than ``MAX_KINDS`` of them.
    """
    if isinstance(kinds, str):
        kinds = [kinds]
    parts = [part.strip().lower() for text in kinds or () for part in text.split(",") if part.strip()]
    if len(parts) > MAX_KINDS:
        raise ValidationError(f"At most {MAX_KINDS} kinds", field="kinds")
    wanted = set(parts)
    if not wanted:
        return default_kinds()
    unknown = wanted - known_kinds()
    if unknown:
        raise ValidationError(
            f"Unknown kinds: {', '.join(sorted(unknown))[:200]}; use {', '.join(sorted(known_kinds()))}",
            field="kinds",
        )
    return frozenset(wanted)


#: The years a bound may fall in: a calendar has no use for others, and the date arithmetic stays in range.
MIN_YEAR, MAX_YEAR = 1900, 9000


def calendar_window(
    window: TimeWindow | None,
    timezone: str | None,
    now: datetime | None = None,
    *,
    max_days: int = MAX_WINDOW_DAYS,
) -> CalendarWindow:
    """The read's window in the reader's zone; the defaults for missing bounds; 422 past *max_days* (366) days.

    Without ``since`` it starts today (or seven days before ``until``);
    without ``until`` it ends seven days after ``since``'s day (that day
    included). ``as_of`` is not taken.
    """
    zone = recipient_timezone(timezone)
    zone_name = getattr(zone, "key", None) or "UTC"
    moment = (now or utc_now()).astimezone(UTC)
    today = moment.astimezone(zone).date()
    since, until = _bounds(window or TimeWindow(), zone, today)
    if since > until:
        raise ValidationError("since must not be after until", field=UNTIL)
    result = CalendarWindow(since=since, until=until, zone=zone, zone_name=zone_name, today=today, now=moment)
    if result.days > max_days:
        raise ValidationError(f"The window is at most {max_days} days", field=UNTIL)
    return result


def _bounds(window: TimeWindow, zone: tzinfo, today: date) -> tuple[datetime, datetime]:
    """*window*'s bounds, each missing one by default: since today (or a week before until), until a week after."""
    if window.as_of is not None:
        raise ValidationError("as_of is not supported here", field="as_of")
    since, until = window.since, window.until
    for name, bound in ((SINCE, since), (UNTIL, until)):
        if bound is not None and not MIN_YEAR <= bound.year <= MAX_YEAR:
            raise ValidationError(f"{name} must be between the years {MIN_YEAR} and {MAX_YEAR}", field=name)
    if since is None:
        last = (until - timedelta(microseconds=1)).astimezone(zone).date() if until else None
        since = day_start(last - timedelta(days=DEFAULT_DAYS_AHEAD) if last else today, zone)
    if until is None:
        until = day_start(since.astimezone(zone).date() + timedelta(days=DEFAULT_DAYS_AHEAD + 1), zone)
    return since, until


def day_start(day: date, zone: tzinfo) -> datetime:
    """The UTC instant *day* starts in *zone*."""
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)


async def assignee_id(
    session: AsyncSession, reader: User, scope: ResolvedScope, assignee: str | User | None
) -> int | None:
    """The id of the person a project read is narrowed to (``me`` is the reader); None for no filter.

    A :class:`User` is taken as already resolved (``calendar_access.assignee_filter``). 422
    (``assignee``) outside a project scope; the uniform 404 for a login the reader may not list.
    """
    if assignee is None or isinstance(assignee, str) and not assignee.strip():
        return None
    if scope.project is None:
        raise ValidationError("assignee narrows a project scope only", field="assignee")
    if isinstance(assignee, User):
        return assignee.id
    wanted = assignee.strip()
    if wanted.lower() == SCOPE_ME:
        return reader.id
    return (await listed_assignee(session, reader, wanted)).id


def _sort_key(window: CalendarWindow, item: CalendarItem) -> tuple:
    timed = not item.all_day
    at = item.start if isinstance(item.start, datetime) else None
    return (
        item.listed_on(window),
        0 if timed else 1,
        at.timestamp() if at is not None else 0.0,
        _KIND_ORDER.get(item.kind, len(_KIND_ORDER)),
        item.project_key,
        item.display_ref or "",
        item.title,
        item.source_id or 0,
    )


class CalendarService:
    """The calendar items of a scope and window, for a reader (see the module docstring).

    *limit* (1 to ``MAX_ITEMS``) is the most items an answer keeps; ``truncated`` says there were more. A page
    that shows fewer than the agenda (the grids) builds its service with its own, so a crowded series is not
    expanded beyond what the page shows.
    """

    def __init__(self, limit: int | None = None) -> None:
        self._limit = limit

    @property
    def limit(self) -> int:
        """The most items an answer keeps: the service's own, at least 1 and never above the current ``MAX_ITEMS``."""
        return MAX_ITEMS if self._limit is None else max(1, min(self._limit, MAX_ITEMS))

    async def items(
        self,
        session: AsyncSession,
        reader: User,
        scope: str | CalendarScope | ResolvedScope | None = None,
        window: TimeWindow | CalendarWindow | None = None,
        kinds: Iterable[str] | str | None = None,
        *,
        now: datetime | None = None,
        max_days: int = MAX_WINDOW_DAYS,
        open_only: bool = False,
        assignee: str | User | None = None,
        span_replaces_due: bool = False,
    ) -> CalendarResult:
        """The items *reader* may see, in order; see the module docstring for the arguments and limits.

        *max_days* widens the longest window for a caller that is not a
        request's choice (the ICS feeds read 30 days back and 365 ahead).
        *open_only* leaves closed issues out before the limit and skips the
        overdue list (the feeds show neither). *assignee* narrows a project
        scope to one person (see the module docstring). *span_replaces_due*
        lists an issue that has both dates once, as its ``issue_span`` item
        (:attr:`~specivo.services.calendar_model.CalendarQuery.span_replaces_due`).

        A caller that has already resolved the scope (a :class:`ResolvedScope`
        for *reader*) or the window (a :class:`CalendarWindow`, then *now* and
        *max_days* are not read) passes them as they are, and they are not
        looked up again: the ICS feeds resolve both once for the items and
        their other events. A resolved scope may carry the reader's
        ``readable_issues_clause`` too (the timeline builds it once per read).
        """
        parsed = scope.scope if isinstance(scope, ResolvedScope) else parse_scope(scope)
        wanted = parse_kinds(kinds)
        frame = (
            window
            if isinstance(window, CalendarWindow)
            else calendar_window(window, reader.timezone, now, max_days=max_days)
        )
        resolved = scope if isinstance(scope, ResolvedScope) else await resolve_scope(session, reader, parsed)
        query = CalendarQuery(
            session=session,
            reader=reader,
            scope=resolved,
            window=frame,
            kinds=wanted,
            open_only=open_only,
            span_replaces_due=span_replaces_due,
            assignee_id=await assignee_id(session, reader, resolved, assignee),
            limit=self.limit,
        )
        found: list[CalendarItem] = []
        for provider in _PROVIDERS:
            if provider.kinds & wanted:
                found += await provider.items(query)
        found.sort(key=lambda item: _sort_key(frame, item))
        overdue, more_overdue = ([], False) if open_only else await overdue_items(query)
        return CalendarResult(
            scope=parsed,
            window=frame,
            items=found[: self.limit],
            overdue=overdue,
            truncated=len(found) > self.limit,
            overdue_truncated=more_overdue,
            project_id=getattr(resolved.project, "id", None),
            project_key=getattr(resolved.project, "key", None),
        )

    @staticmethod
    def nothing(reader: User, scope: ResolvedScope, window: TimeWindow) -> CalendarResult:
        """The answer of a read that asks for no kinds (a page whose filter unticks them all): no items, no overdue.

        *scope* is resolved already, so the reader's access to it was checked; *window* is checked as for
        :meth:`items`.
        """
        return CalendarResult(
            scope=scope.scope,
            window=calendar_window(window, reader.timezone),
            project_id=getattr(scope.project, "id", None),
            project_key=getattr(scope.project, "key", None),
        )
