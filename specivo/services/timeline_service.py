"""A project timeline (Gantt): rows with dates, ``precedes`` dependencies, version and sprint markers.

:meth:`TimelineService.build` answers ``GET /api/v1/projects/{key}/timeline/``
for one reader:

- **rows**: the project's issues with a start or a due date whose dates touch
  the window, at most :data:`MAX_ROWS` (``truncated`` when more match). Each
  has a shape (:func:`~specivo.services.timeline_layout.shape_of`), its
  group, its parent's ref (when the reader may see the parent), status,
  ``done_ratio``, the calendar's markers
  (:func:`~specivo.services.calendar_markers.issue_markers`), ``editable``,
  ``derived`` (a parent, whose dates follow its children) and
  ``lock_version``. Order and grouping: :mod:`specivo.services.timeline_layout`.
- **dependencies**: ``precedes`` relations between two rows, with ``delay``
  and ``violated`` (the successor starts before the predecessor's due date
  plus the delay: ``scheduling_planner.violations``; a delay of 0 and none are
  the same).
- **markers**: the project's versions with a date and sprints in the window
  (``CalendarService``: the same items and ``version_overdue`` as the agenda).
- **unscheduled**: matching issues with neither date, at most
  :data:`MAX_ROWS` (``unscheduled_truncated``).

**Window.** ``since`` / ``until`` (the shared time window, read in the
reader's time zone; ``until`` inclusive of a date). Without a bound, that end
is the earliest start (or latest due) of the matching open issues, padded by
a week; without open issues, of all matching issues; without any, today. A
default end stays within the years 1900-9000. An open issue with a start and
no due date runs until today (an ``open`` bar is still going), so it stays in
a window that starts after its start date.

**Cap.** When more than :data:`MAX_ROWS` issues match, the rows kept are the
ones nearest today: current and future work first, then past work, most
recent first. The kept rows are then laid out in date order.

**Visibility.** Every filter is SQL before the cap: an issue the reader may
not see (``IssueService.visible_issues_clause``: roles, private issues, an API
key's project limit) is no row, no end of a dependency, not unscheduled and
not counted. A parent the reader may not see is not named. A project that
does not exist, one the reader may not read and one with issue tracking off
answer the same 404; so does an assignee filter naming a person the reader
may not list.

**Derived.** An issue with any child is a parent, whether or not the reader
may see the child: the scheduling cascade derives its dates from all of them
and refuses to move it, so it is ``derived`` and not ``editable``. (The same
fact is in the issue's ``lft`` / ``rgt`` in the issue API.)

**Editable.** The reader holds ``edit_issues`` in the project, the issue is
open and it is no parent. For an agent working for a person, the person must
be active, hold ``edit_issues`` and see the issue too (what the scheduling
preview would refuse otherwise). Workflow field rules are not read here; the
preview reports them.

**Queries.** A fixed number, whatever the number of rows: everything per row
is loaded in batches.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import recipient_timezone
from specivo.core.sql_ids import id_in
from specivo.core.time_window import SINCE, UNTIL, TimeWindow
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.calendar_access import (
    has_issue_module,
    listed_assignee,
    project_not_found,
    readable_issues_clause,
    resolve_scope,
)
from specivo.services.calendar_markers import CLOSED_CATEGORIES, PRECEDES, IssueFacts, issue_markers
from specivo.services.calendar_model import SCOPE_ME, SCOPE_PROJECT, SPRINT, VERSION, CalendarScope, Marker
from specivo.services.calendar_service import MAX_YEAR, MIN_YEAR, CalendarService, day_start, utc_now
from specivo.services.entity_link_types import issue_ref, issue_url
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.scheduling_planner import Link, Node, violations
from specivo.services.timeline_groups import GroupFacts, Named, grouper
from specivo.services.timeline_layout import DEFAULT_GROUPING, GROUPINGS, Group, Placed, arrange, shape_of

#: The most rows (and unscheduled issues) one answer holds.
MAX_ROWS = 500
#: Days added before the earliest and after the latest date of a default window.
WINDOW_PADDING_DAYS = 7
#: Filter values that mean "without one".
NONE = "none"
#: Status filter sentinels (any other value is a status id or name).
STATUS_OPEN, STATUS_CLOSED, STATUS_ALL = "open", "closed", "all"
#: The largest id a filter may name (ids are int4).
MAX_ID = 2**31 - 1
#: The calendar's window limit, lifted for the markers: the timeline window is already within the years 1900-9000.
UNBOUNDED_DAYS = (MAX_YEAR - MIN_YEAR + 1) * 366
#: The first and last day a window may hold.
FIRST_DAY, LAST_DAY = date(MIN_YEAR, 1, 1), date(MAX_YEAR, 12, 30)


@dataclass(frozen=True, slots=True)
class TimelineFilters:
    """What narrows a timeline: the window, a version, a sprint, an assignee and a status (all optional)."""

    window: TimeWindow = field(default_factory=TimeWindow)
    #: A version id or ``none``.
    version: str | None = None
    #: A sprint id or ``none``.
    sprint: str | None = None
    #: A login, ``me`` or ``none``.
    assignee: str | None = None
    #: ``open``, ``closed``, ``all`` (default), a status id or a status name.
    status: str | None = None


@dataclass(frozen=True, slots=True)
class TimelineRow:
    """One issue of the timeline (scheduled or not), as the reader may see it."""

    id: int
    ref: str
    url: str
    title: str
    start: date | None
    due: date | None
    status: str
    closed: bool
    done_ratio: int
    lock_version: int
    derived: bool
    editable: bool
    parent: str | None = None
    group: str | None = None
    markers: tuple[Marker, ...] = ()

    @property
    def shape(self) -> str | None:
        return shape_of(self.start, self.due)

    def as_dict(self) -> dict[str, Any]:
        """The row as JSON (``TimelineRowOut``)."""
        return {
            "ref": self.ref,
            "url": self.url,
            "title": self.title,
            "start": self.start,
            "due": self.due,
            "shape": self.shape,
            "group": self.group,
            "parent": self.parent,
            "status": self.status,
            "closed": self.closed,
            "done_ratio": self.done_ratio,
            "markers": [marker.as_dict() for marker in self.markers],
            "editable": self.editable,
            "derived": self.derived,
            "lock_version": self.lock_version,
        }


@dataclass(frozen=True, slots=True)
class Dependency:
    """A ``precedes`` relation between two rows."""

    predecessor: str
    successor: str
    delay: int | None
    violated: bool


@dataclass(frozen=True, slots=True)
class TimelineMarker:
    """A version's date (``on``) or a sprint's range (``start`` .. ``end``)."""

    kind: str
    name: str
    url: str
    closed: bool
    on: date | None = None
    start: date | None = None
    end: date | None = None
    markers: tuple[Marker, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """The marker as JSON (``TimelineMarkerOut``)."""
        return {
            "kind": self.kind,
            "name": self.name,
            "url": self.url,
            "closed": self.closed,
            "date": self.on,
            "start": self.start,
            "end": self.end,
            "markers": [marker.as_dict() for marker in self.markers],
        }


@dataclass(slots=True)
class Timeline:
    """What :meth:`TimelineService.build` answers."""

    project_key: str
    grouping: str
    first_day: date
    last_day: date
    today: date
    timezone: str
    groups: list[Group]
    rows: list[TimelineRow]
    dependencies: list[Dependency]
    markers: list[TimelineMarker]
    unscheduled: list[TimelineRow]
    truncated: bool
    unscheduled_truncated: bool

    def as_dict(self) -> dict[str, Any]:
        """The timeline as JSON (``TimelineOut``)."""
        return {
            "project": self.project_key,
            "group": self.grouping,
            "window": {
                "first_day": self.first_day,
                "last_day": self.last_day,
                "today": self.today,
                "timezone": self.timezone,
            },
            "groups": [{"key": g.key, "label": g.label} for g in self.groups],
            "rows": [row.as_dict() for row in self.rows],
            "dependencies": [
                {"from": d.predecessor, "to": d.successor, "delay": d.delay, "violated": d.violated}
                for d in self.dependencies
            ],
            "markers": [marker.as_dict() for marker in self.markers],
            "unscheduled": [row.as_dict() for row in self.unscheduled],
            "truncated": self.truncated,
            "unscheduled_truncated": self.unscheduled_truncated,
        }


@dataclass(frozen=True, slots=True)
class _Days:
    """The window as the reader's days: either end None when not asked for."""

    first: date | None
    last: date | None


def parse_grouping(value: str | None) -> str:
    """The grouping asked for (``version`` by default); 422 (``group``) for another."""
    wanted = (value or DEFAULT_GROUPING).strip().lower()
    if wanted not in GROUPINGS:
        raise ValidationError(f"group is one of {', '.join(GROUPINGS)}", field="group")
    return wanted


def _id_or_none(value: str | None, name: str) -> int | str | None:
    """A version or sprint filter: an id, ``none``, or None (no filter); 422 (*name*) for another value."""
    text = (value or "").strip().lower()
    if not text:
        return None
    if text == NONE:
        return NONE
    if _is_id(text):
        return int(text)
    raise ValidationError(f"{name} is an id or 'none'", field=name)


def _is_id(text: str) -> bool:
    """*text* is an int4 id: ASCII digits only, at most :data:`MAX_ID`."""
    return text.isascii() and text.isdigit() and len(text) <= 10 and int(text) <= MAX_ID


def _on(column: InstrumentedAttribute[int | None], wanted: int | str | None) -> ColumnElement[bool] | None:
    if wanted is None:
        return None
    return column.is_(None) if wanted == NONE else column == wanted


def _window_days(window: TimeWindow, reader: User) -> _Days:
    """The reader's first and last day of *window* (``until`` exclusive); 422 outside the years 1900-9000."""
    if window.as_of is not None:
        raise ValidationError("as_of is not supported here", field="as_of")
    zone = recipient_timezone(reader.timezone)
    for name, bound in ((SINCE, window.since), (UNTIL, window.until)):
        if bound is not None and not MIN_YEAR <= bound.year <= MAX_YEAR:
            raise ValidationError(f"{name} must be between the years {MIN_YEAR} and {MAX_YEAR}", field=name)
    first = window.since.astimezone(zone).date() if window.since is not None else None
    last = (window.until - timedelta(microseconds=1)).astimezone(zone).date() if window.until is not None else None
    return _Days(first, last)


def _first_date() -> ColumnElement[date]:
    return func.coalesce(Issue.start_date, Issue.due_date)


def _last_date(today: date) -> ColumnElement[date]:
    """The due date; the start date without one; for an open issue with a start only, today at the earliest."""
    still_open = and_(Issue.due_date.is_(None), IssueStatus.category.not_in(CLOSED_CATEGORIES))
    return case(
        (still_open, func.greatest(Issue.start_date, today)), else_=func.coalesce(Issue.due_date, Issue.start_date)
    )


def _overlaps(days: _Days, today: date, open_ids: Sequence[int]) -> list[ColumnElement[bool]]:
    """A scheduled issue's dates touch the asked days (an end not asked for does not limit).

    ``_first_date() <= last`` and ``_last_date(today) >= first``, written out
    so that each alternative is served by one of the partial date indexes (a
    ``coalesce`` or a ``CASE`` over both columns reads every issue of the
    project): a due date from *first* on (``ix_issues_project_due_date``), a
    start from *first* on without a due date (``ix_issues_project_start_date``),
    and, when today is in or after the asked days, an open issue with a start
    and no due date, which runs until today (``ix_issues_project_dated_status``
    by its status, one of *open_ids*: the statuses not in a closed category).
    Only for issues with a date: an open issue with neither would run until
    today under ``_last_date`` but matches no alternative here.
    """
    parts: list[ColumnElement[bool]] = []
    if days.last is not None:
        parts.append(or_(Issue.start_date <= days.last, and_(Issue.start_date.is_(None), Issue.due_date <= days.last)))
    if days.first is not None:
        ends: list[ColumnElement[bool]] = [
            Issue.due_date >= days.first,
            and_(Issue.due_date.is_(None), Issue.start_date >= days.first),
        ]
        if today >= days.first:
            ends.append(and_(Issue.due_date.is_(None), Issue.start_date.is_not(None), id_in(Issue.status_id, open_ids)))
        parts.append(or_(*ends))
    return parts


async def _open_status_ids(session: AsyncSession) -> list[int]:
    """The statuses an issue is open in (not in a closed category): an open issue's bar runs until today."""
    stmt = select(IssueStatus.id).where(IssueStatus.category.not_in(CLOSED_CATEGORIES))
    return list((await session.execute(stmt)).scalars())


def _scheduled() -> ColumnElement[bool]:
    """The issue has a start or a due date (each alternative is one of the partial date indexes' conditions)."""
    return or_(Issue.start_date.is_not(None), Issue.due_date.is_not(None))


def _nearest_today(today: date) -> list[ColumnElement[Any]]:
    """The order keeping the rows nearest *today* under the cap: current and future, then past, latest first."""
    past = _last_date(today) < today
    return [case((past, 1), else_=0), case((past, _last_date(today))).desc().nulls_first(), _first_date()]


def _nearest_candidates(
    conditions: Sequence[ColumnElement[bool]], today: date, open_ids: Sequence[int]
) -> Select[tuple[int]]:
    """Bound each date-index walk before applying the timeline's combined order.

    Current and future rows sort by their first date; past rows sort by
    their last date, descending. Each group uses a single date column when
    split by the presence of a start or due date. These arms are disjoint,
    and a row outside its arm's limit cannot reach the combined limit.
    """
    starts = Issue.start_date.is_not(None)
    no_due = Issue.due_date.is_(None)
    current_start = or_(
        Issue.due_date >= today, and_(no_due, or_(Issue.start_date >= today, id_in(Issue.status_id, open_ids)))
    )
    past_start = and_(no_due, Issue.start_date < today, Issue.status_id.not_in(open_ids))
    arms = (
        (and_(starts, current_start), (Issue.start_date.asc(),)),
        (and_(Issue.start_date.is_(None), Issue.due_date >= today), (Issue.due_date.asc(),)),
        (Issue.due_date < today, (Issue.due_date.desc(), _first_date().asc())),
        (past_start, (Issue.start_date.desc(),)),
    )
    candidates = union_all(
        *(
            select(Issue.id).where(*conditions, condition).order_by(*order, Issue.id).limit(MAX_ROWS + 1)
            for condition, order in arms
        )
    ).subquery()
    return select(candidates.c.id)


def _key_of(ref: str) -> tuple[str, int] | None:
    """The project key and number of an issue key (``ACME-12``: ``("ACME", 12)``); None for anything else."""
    prefix, _sep, number = ref.strip().rpartition("-")
    if not prefix or len(prefix) > 128 or not _is_id(number):
        return None
    return prefix.upper(), int(number)


def _pad(day: date, days: int) -> date:
    try:
        return day + timedelta(days=days)
    except OverflowError:
        return date.max if days > 0 else date.min


def _clamp(day: date) -> date:
    """*day* within the years a window may hold."""
    return min(max(day, FIRST_DAY), LAST_DAY)


@dataclass(frozen=True, slots=True)
class _Clock:
    """The reader's time zone, "now" and today there."""

    zone_name: str
    now: datetime
    today: date

    @classmethod
    def of(cls, reader: User, now: datetime | None) -> _Clock:
        zone = recipient_timezone(reader.timezone)
        moment = (now or utc_now()).astimezone(UTC)
        return cls(getattr(zone, "key", None) or "UTC", moment, moment.astimezone(zone).date())


def window_of(days: _Days, span: tuple[date | None, date | None], today: date) -> tuple[date, date]:
    """The first and last day: as asked, else the *span* of the issues padded by a week, else around *today*."""
    earliest, latest = span
    first = days.first or (_pad(earliest, -WINDOW_PADDING_DAYS) if earliest else None)
    last = days.last or (_pad(latest, WINDOW_PADDING_DAYS) if latest else None)
    first = _clamp(first or min(_pad(today, -WINDOW_PADDING_DAYS), last or today))
    return first, _clamp(last or max(_pad(today, WINDOW_PADDING_DAYS), first))


class TimelineService:
    """The timeline of one project for one reader (see the module docstring)."""

    async def build(
        self,
        session: AsyncSession,
        reader: User,
        project: str,
        filters: TimelineFilters | None = None,
        group: str | None = None,
        *,
        now: datetime | None = None,
    ) -> Timeline:
        """The timeline of project *project* (its key) for *reader*; *now* replaces the clock in tests."""
        filters = filters or TimelineFilters()
        grouping = parse_grouping(group)
        days = _window_days(filters.window, reader)
        found = await _project(session, reader, project)
        clock = _Clock.of(reader, now)

        base = await self._base(session, reader, found, filters)
        scheduled = [*base, _scheduled()]
        today = clock.today
        open_ids = await _open_status_ids(session)
        span = (None, None) if days.first and days.last else await _span(session, scheduled, days, today, open_ids)
        first, last = window_of(days, span, today)
        in_window = [*scheduled, *_overlaps(_Days(first, last), today, open_ids)]
        if days.first is None and days.last is None:
            in_window = [Issue.id.in_(_nearest_candidates(in_window, today, open_ids))]
        rows, more = await self._read(session, in_window, _nearest_today(today))
        rows.sort(key=lambda r: (r.start_date or r.due_date, r.id))
        loose, more_loose = await self._read(
            session, [*base, Issue.start_date.is_(None), Issue.due_date.is_(None)], [Issue.id.desc()]
        )
        shown, parents = await _shown(session, reader, found.id, rows, loose, clock.today)
        placed = await _placed(session, reader, grouping, rows, parents)
        return Timeline(
            project_key=found.key,
            grouping=grouping,
            first_day=first,
            last_day=last,
            today=clock.today,
            timezone=clock.zone_name,
            groups=list(dict.fromkeys(p.group for p in placed)),
            rows=[replace(shown[p.id], group=p.group.key) for p in placed],
            dependencies=await _dependencies(session, rows),
            markers=await _plan_markers(session, reader, found, first, last, clock.now),
            unscheduled=[shown[r.id] for r in loose],
            truncated=more,
            unscheduled_truncated=more_loose,
        )

    async def row(self, session: AsyncSession, reader: User, project: str, ref: str) -> TimelineRow:
        """Issue *ref* of project *project* as a row of its timeline: dates, ``lock_version``, ``editable``.

        What the timeline's date form shows (no markers, no group). The same
        404 as for the project when *reader* may not read it, and a 404 for an
        issue that is not one of its issues *reader* may see, whatever the
        reason (another project's issue included).
        """
        found = await _project(session, reader, project)
        key = _key_of(ref)
        if key is None:
            raise NotFoundError(f"Issue '{ref[:64]}' not found")
        base = await self._base(session, reader, found, TimelineFilters())
        conditions = [*base, Issue.project_key == key[0], Issue.sequence_number == key[1]]
        rows, _more = await self._read(session, conditions, [Issue.id])
        if not rows:
            raise NotFoundError(f"Issue '{ref[:64]}' not found")
        return _row(rows[0], await _editable(session, reader, found.id, rows), {}, ())

    @staticmethod
    async def _base(
        session: AsyncSession, reader: User, project: Project, filters: TimelineFilters
    ) -> list[ColumnElement[bool]]:
        """The conditions every row meets: the project, the reader's visibility and the filters."""
        parts: list[ColumnElement[bool] | None] = [
            Issue.project_id == project.id,
            await readable_issues_clause(session, reader),
            _on(Issue.fixed_version_id, _id_or_none(filters.version, "version")),
            _on(Issue.sprint_id, _id_or_none(filters.sprint, "sprint")),
            await _assignee_clause(session, reader, filters.assignee),
            await _status_clause(session, filters.status),
        ]
        return [part for part in parts if part is not None]

    @staticmethod
    async def _read(
        session: AsyncSession, conditions: Sequence[ColumnElement[bool]], order: Sequence[Any]
    ) -> tuple[list[_Read], bool]:
        """At most :data:`MAX_ROWS` issues meeting *conditions*, in *order*; and whether more matched."""
        child = aliased(Issue)
        stmt = (
            select(
                Issue.id,
                Issue.project_key,
                Issue.sequence_number,
                Issue.subject,
                Issue.start_date,
                Issue.due_date,
                Issue.parent_id,
                Issue.fixed_version_id,
                Issue.sprint_id,
                Issue.assigned_to_id,
                Issue.done_ratio,
                Issue.lock_version,
                IssueStatus.name.label("status_name"),
                IssueStatus.category.in_(CLOSED_CATEGORIES).label("closed"),
                exists(select(child.id).where(child.parent_id == Issue.id)).label("is_parent"),
            )
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(*conditions)
            .order_by(*order, Issue.id)
            .limit(MAX_ROWS + 1)
        )
        found = [_Read(**row._mapping) for row in (await session.execute(stmt)).all()]
        return found[:MAX_ROWS], len(found) > MAX_ROWS


@dataclass(frozen=True, slots=True)
class _Read:
    """The columns of one issue as read."""

    id: int
    project_key: str
    sequence_number: int
    subject: str
    start_date: date | None
    due_date: date | None
    parent_id: int | None
    fixed_version_id: int | None
    sprint_id: int | None
    assigned_to_id: int | None
    done_ratio: int
    lock_version: int
    status_name: str
    closed: bool
    is_parent: bool

    @property
    def ref(self) -> str:
        return issue_ref(self.project_key, self.sequence_number)


def _row(read: _Read, editable: set[int], parents: dict[int, Named], markers: tuple[Marker, ...]) -> TimelineRow:
    parent = parents.get(read.id)
    return TimelineRow(
        id=read.id,
        ref=read.ref,
        url=issue_url(read.ref),
        title=read.subject,
        start=read.start_date,
        due=read.due_date,
        status=read.status_name,
        closed=bool(read.closed),
        done_ratio=read.done_ratio,
        lock_version=read.lock_version,
        derived=bool(read.is_parent),
        editable=read.id in editable and not read.closed and not read.is_parent,
        parent=parent.ref if parent else None,
        markers=markers,
    )


def _group_facts(rows: Sequence[_Read], parents: dict[int, Named]) -> GroupFacts:
    return GroupFacts(
        rows={r.id: Named(r.ref, r.subject) for r in rows},
        version_of={r.id: r.fixed_version_id for r in rows},
        assignee_of={r.id: r.assigned_to_id for r in rows},
        parent_of=parents,
    )


async def _visible_parents(session: AsyncSession, reader: User, rows: Sequence[_Read]) -> dict[int, Named]:
    """For each row whose parent the reader may see: ``(parent id, parent)``; one query."""
    wanted = sorted({r.parent_id for r in rows if r.parent_id is not None})
    if not wanted:
        return {}
    stmt = select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.subject).where(
        id_in(Issue.id, wanted), await readable_issues_clause(session, reader)
    )
    seen = {
        row.id: Named(issue_ref(row.project_key, row.sequence_number), row.subject)
        for row in (await session.execute(stmt)).all()
    }
    return {r.id: seen[r.parent_id] for r in rows if r.parent_id is not None and r.parent_id in seen}


async def _assignee_clause(session: AsyncSession, reader: User, value: str | None) -> ColumnElement[bool] | None:
    """``none``: unassigned; ``me``: the reader; a login: that person, if *reader* may list them (else 404)."""
    text = (value or "").strip()
    if not text:
        return None
    if text.lower() == NONE:
        return Issue.assigned_to_id.is_(None)
    if text.lower() == SCOPE_ME:
        return Issue.assigned_to_id == reader.id
    return Issue.assigned_to_id == (await listed_assignee(session, reader, text)).id


async def _status_clause(session: AsyncSession, value: str | None) -> ColumnElement[bool] | None:
    text = (value or "").strip()
    if not text or text.lower() == STATUS_ALL:
        return None
    if text.lower() == STATUS_OPEN:
        return IssueStatus.category.not_in(CLOSED_CATEGORIES)
    if text.lower() == STATUS_CLOSED:
        return IssueStatus.category.in_(CLOSED_CATEGORIES)
    if text.isdigit() and not _is_id(text):
        raise ValidationError("status is open, closed, all, a status id or a status name", field="status")
    return Issue.status_id == await IssueService().resolve_status_filter(session, text[:100])


async def _editable(session: AsyncSession, reader: User, project_id: int, rows: Sequence[_Read]) -> set[int]:
    """The ids among *rows* whose dates *reader* may change (before the open and parent rules)."""
    ids = [r.id for r in rows]
    if not ids or not await check_permission(reader, project_id, Permission.EDIT_ISSUES, session):
        return set()
    principal = acting_principal.principal_for(reader.id)
    if principal is None or not principal.acts_for_someone_else:
        return set(ids)
    # An agent working for a person: the scheduling preview refuses what the person could not write.
    if await acting_principal.person_refusal(session, reader, Permission.EDIT_ISSUES, project_id) is not None:
        return set()
    person = await session.get(User, principal.on_behalf_of_id)
    if person is None or person.is_anonymous:  # the preview takes an anonymous person as inactive
        return set()
    clause = await IssueService().visible_issues_clause(session, person)
    stmt = select(Issue.id).where(id_in(Issue.id, ids), *([clause] if clause is not None else []))
    return set((await session.execute(stmt)).scalars())


async def _project(session: AsyncSession, reader: User, key: str) -> Project:
    """The project *key* names, if *reader* may read its issues; else the uniform 404."""
    found = (await resolve_scope(session, reader, CalendarScope(SCOPE_PROJECT, key))).project
    if found is None or not await has_issue_module(session, found.id):
        raise project_not_found(key)
    return found


async def _span(
    session: AsyncSession, scheduled: list[ColumnElement[bool]], days: _Days, today: date, open_ids: Sequence[int]
) -> tuple[date | None, date | None]:
    """The earliest first and latest last date of the open issues meeting *scheduled* within *days* (else of all).

    Open by status id (*open_ids*), so ``ix_issues_project_dated_status`` reads
    only the project's open dated issues.
    """
    conditions = [*scheduled, *_overlaps(days, today, open_ids)]
    open_only = id_in(Issue.status_id, open_ids)
    span: tuple[date | None, date | None] = (None, None)
    for extra in ([open_only], []):
        stmt = (
            select(func.min(_first_date()), func.max(_last_date(today)))
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(*conditions, *extra)
        )
        span = tuple((await session.execute(stmt)).one())  # type: ignore[assignment]
        if span[0] is not None:
            break
    return span


async def _shown(
    session: AsyncSession, reader: User, project_id: int, rows: list[_Read], loose: list[_Read], today: date
) -> tuple[dict[int, TimelineRow], dict[int, Named]]:
    """Every row (scheduled or not) as shown, by id, with the parents *reader* may see."""
    every = rows + loose
    editable = await _editable(session, reader, project_id, every)
    parents = await _visible_parents(session, reader, every)
    facts = [IssueFacts(r.id, r.start_date, r.due_date, r.closed, r.fixed_version_id, r.sprint_id) for r in rows]
    markers = await issue_markers(session, reader, facts, today)
    return {r.id: _row(r, editable, parents, markers.get(r.id, ())) for r in every}, parents


async def _placed(
    session: AsyncSession, reader: User, grouping: str, rows: list[_Read], parents: dict[int, Named]
) -> list[Placed[int]]:
    """The scheduled rows' ids in their listed order, each with its group."""
    group_of = await grouper(session, reader, grouping, _group_facts(rows, parents))
    return arrange([r.id for r in rows], {r.id: r.parent_id for r in rows}.get, group_of)


async def _dependencies(session: AsyncSession, rows: Sequence[_Read]) -> list[Dependency]:
    """The ``precedes`` relations between two of *rows*, with whether the successor's dates break them."""
    ids = [r.id for r in rows]
    if not ids:
        return []
    stmt = (
        select(IssueRelation.issue_from_id, IssueRelation.issue_to_id, IssueRelation.delay)
        .where(
            IssueRelation.relation_type == PRECEDES,
            id_in(IssueRelation.issue_from_id, ids),
            id_in(IssueRelation.issue_to_id, ids),
        )
        .order_by(IssueRelation.id)
    )
    links = [Link(pred, succ, delay) for pred, succ, delay in (await session.execute(stmt)).tuples().all()]
    by_id = {r.id: r for r in rows}
    nodes = [Node(r.id, r.start_date, r.due_date, closed=bool(r.closed)) for r in rows]
    broken = {(v.predecessor_id, v.successor_id) for v in violations(nodes, links)}
    return [
        Dependency(
            by_id[link.predecessor_id].ref,
            by_id[link.successor_id].ref,
            link.delay,
            (link.predecessor_id, link.successor_id) in broken,
        )
        for link in links
    ]


async def _plan_markers(
    session: AsyncSession, reader: User, project: Project, first: date, last: date, now: datetime
) -> list[TimelineMarker]:
    """The project's dated versions and its sprints in the window, as the agenda lists them."""
    zone = recipient_timezone(reader.timezone)
    # The calendar checks the years of the UTC instants: keep them within its years in every time zone.
    since = max(day_start(first, zone), datetime(MIN_YEAR, 1, 1, tzinfo=UTC))
    until = min(day_start(last + timedelta(days=1), zone), datetime(MAX_YEAR, 12, 31, tzinfo=UTC))
    result = await CalendarService().items(
        session,
        reader,
        CalendarScope(SCOPE_PROJECT, project.key),
        TimeWindow(since=since, until=until),
        [VERSION, SPRINT],
        now=now,
        max_days=UNBOUNDED_DAYS,
    )
    out: list[TimelineMarker] = []
    for item in result.items:
        common = {"name": item.title, "url": item.url, "closed": item.closed, "markers": item.markers}
        start = item.start if isinstance(item.start, date) and not isinstance(item.start, datetime) else None
        if item.kind == VERSION:
            out.append(TimelineMarker(VERSION, on=start, **common))  # type: ignore[arg-type]
        else:
            end = item.end if isinstance(item.end, date) and not isinstance(item.end, datetime) else None
            out.append(TimelineMarker(SPRINT, start=start, end=end or start, **common))  # type: ignore[arg-type]
    return out
