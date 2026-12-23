"""A project timeline (Gantt): rows with dates, ``precedes`` dependencies, version and sprint markers.

:meth:`TimelineService.build` answers ``GET /api/v1/projects/{key}/timeline/``
for one reader:

- **rows**: the project's issues with a start or a due date whose dates touch
  the window, at most :data:`MAX_ROWS` (``truncated`` when more match). Each
  has a shape (:func:`~specivo.services.timeline_layout.shape_of`), its
  group, its parent's ref (when the reader may see the parent), status,
  ``done_ratio``, the calendar's markers
  (:func:`~specivo.services.calendar_markers.issue_markers`), ``editable``,
  ``derived`` (a parent, whose dates follow its children),
  ``lock_version``, its ``assignee`` (login and name, when the reader may
  list the person) and its ``version`` (id and name, when the reader may read
  the version's project). Order and grouping:
  :mod:`specivo.services.timeline_layout`; what a row and a group may name:
  :mod:`specivo.services.timeline_groups`.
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
a window that starts after its start date. ``window.default`` says that at
least one end was not asked for: issues beyond it (old closed work, say) are
not listed, and a wider window may show them.

**Cap.** When more than :data:`MAX_ROWS` issues match, the rows kept are the
ones nearest today: current and future work first, then past work, most
recent first. The kept rows are then laid out in date order.

**Visibility.** Every filter is SQL before the cap: an issue the reader may
not see (``IssueService.visible_issues_clause``: roles, private issues, an API
key's project limit) is no row, no end of a dependency, not unscheduled and
not counted. A parent the reader may not see is not named. A project that
does not exist, one the reader may not read and one with issue tracking off
answer the same 404; so does an assignee filter naming a person the reader
may not list, and a version filter naming a version the reader may not see
from the project (the same 404 as a version that does not exist).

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
is loaded in batches. The project's scope and the reader's
``readable_issues_clause`` are resolved once per read and passed down (to the
markers and the calendar's versions and sprints too).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from specivo.core.constants import MAX_DB_INT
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
from specivo.services.calendar_model import (
    SCOPE_ME,
    SCOPE_PROJECT,
    SPRINT,
    VERSION,
    CalendarScope,
    Marker,
    ResolvedScope,
)
from specivo.services.calendar_service import MAX_YEAR, MIN_YEAR, CalendarService, day_start, utc_now
from specivo.services.entity_link_types import issue_ref, issue_url
from specivo.services.issue_service import IssueService
from specivo.services.issue_statuses import resolve_status_filter
from specivo.services.permission_service import Permission, check_permission
from specivo.services.scheduling_planner import Link, Node, violations
from specivo.services.timeline_dates import (
    Days,
    nearest_candidates,
    nearest_today,
    open_status_ids,
    overlaps,
    scheduled,
    span,
    window_of,
)
from specivo.services.timeline_groups import (
    GroupFacts,
    Named,
    Person,
    VersionName,
    grouper,
    row_people,
    row_versions,
)
from specivo.services.timeline_layout import DEFAULT_GROUPING, GROUPINGS, Group, arrange, shape_of
from specivo.services.version_service import VersionService

#: The most rows (and unscheduled issues) one answer holds.
MAX_ROWS = 500
#: Filter values that mean "without one".
NONE = "none"
#: Status filter sentinels (any other value is a status id or name).
STATUS_OPEN, STATUS_CLOSED, STATUS_ALL = "open", "closed", "all"
#: The largest id a filter may name (ids are int4).
MAX_ID = MAX_DB_INT
#: The calendar's window limit, lifted for the markers: the timeline window is already within the years 1900-9000.
UNBOUNDED_DAYS = (MAX_YEAR - MIN_YEAR + 1) * 366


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
    assignee: Person | None = None
    version: VersionName | None = None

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
            "assignee": self.assignee.as_dict() if self.assignee else None,
            "version": self.version.as_dict() if self.version else None,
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
    #: At least one end of the window was not asked for (see the module docstring).
    default_window: bool = False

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
                "default": self.default_window,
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
    if (wanted := parse_id(text)) is not None:
        return wanted
    raise ValidationError(f"{name} is an id or 'none'", field=name)


def parse_id(text: str) -> int | None:
    """*text* as an int4 id: ASCII digits only, at most :data:`MAX_ID`; else None.

    The one id check of the timeline (its endpoint, its page and the page's URL state).
    ASCII only, since ``"²".isdigit()`` is true and ``int("²")`` fails.
    """
    if text.isascii() and text.isdigit() and len(text) <= 10 and (value := int(text)) <= MAX_ID:
        return value
    return None


def version_not_found(version_id: int) -> NotFoundError:
    """The one answer for a version filter naming a version that does not exist and one the reader may not read."""
    return NotFoundError(f"Version '{version_id}' not found", field="version")


async def version_filter(session: AsyncSession, reader: User, project: Project, value: str | None) -> int | str | None:
    """A version filter of *project*'s timeline: a version id, ``none``, or None (no filter).

    422 (``version``) for a value that is neither an id nor ``none``. An id must name a version
    *reader* may see from *project* (``VersionService.get_visible``: sharing, and a project the reader
    may open; the versions the project's version lists and the page's filter chip show): one that does
    not exist and one the reader may not see answer the same 404, so the filter tells nothing of the
    versions the reader cannot see.
    """
    wanted = _id_or_none(value, "version")
    if isinstance(wanted, int) and await VersionService().get_visible(session, project, reader, wanted) is None:
        raise version_not_found(wanted)
    return wanted


def _on(column: InstrumentedAttribute[int | None], wanted: int | str | None) -> ColumnElement[bool] | None:
    if wanted is None:
        return None
    return column.is_(None) if wanted == NONE else column == wanted


def _window_days(window: TimeWindow, reader: User) -> Days:
    """The reader's first and last day of *window* (``until`` exclusive); 422 outside the years 1900-9000."""
    if window.as_of is not None:
        raise ValidationError("as_of is not supported here", field="as_of")
    zone = recipient_timezone(reader.timezone)
    for name, bound in ((SINCE, window.since), (UNTIL, window.until)):
        if bound is not None and not MIN_YEAR <= bound.year <= MAX_YEAR:
            raise ValidationError(f"{name} must be between the years {MIN_YEAR} and {MAX_YEAR}", field=name)
    first = window.since.astimezone(zone).date() if window.since is not None else None
    last = (window.until - timedelta(microseconds=1)).astimezone(zone).date() if window.until is not None else None
    return Days(first, last)


def _key_of(ref: str) -> tuple[str, int] | None:
    """The project key and number of an issue key (``ACME-12``: ``("ACME", 12)``); None for anything else."""
    prefix, _sep, number = ref.strip().rpartition("-")
    wanted = parse_id(number)
    if not prefix or len(prefix) > 128 or wanted is None:
        return None
    return prefix.upper(), wanted


@dataclass(frozen=True, slots=True)
class _Reading:
    """One read of one project's timeline: the reader, the project's scope and the issues the reader may see.

    Resolved once (:func:`_reading`) and passed down, so neither is looked up twice in one read.
    """

    session: AsyncSession
    reader: User
    project: Project
    #: The reader's ``readable_issues_clause``.
    readable: ColumnElement[bool]
    #: The project's scope, carrying :attr:`readable` for the calendar (``ResolvedScope.readable``).
    scope: ResolvedScope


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
        reading = await _reading(session, reader, project)
        clock = _Clock.of(reader, now)

        base = await self._base(reading, filters)
        dated = [*base, scheduled()]
        today = clock.today
        open_ids = await open_status_ids(session)
        bounds = (None, None) if days.first and days.last else await span(session, dated, days, today, open_ids)
        first, last = window_of(days, bounds, today)
        in_window = [*dated, *overlaps(Days(first, last), today, open_ids)]
        if days.first is None and days.last is None:
            in_window = [Issue.id.in_(nearest_candidates(in_window, today, open_ids, MAX_ROWS))]
        rows, more = await self._read(session, in_window, nearest_today(today))
        rows.sort(key=lambda r: (r.start_date or r.due_date, r.id))
        loose, more_loose = await self._read(
            session, [*base, Issue.start_date.is_(None), Issue.due_date.is_(None)], [Issue.id.desc()]
        )
        shown, facts = await _shown(reading, rows, loose, clock.today)
        placed = arrange([r.id for r in rows], {r.id: r.parent_id for r in rows}.get, grouper(grouping, facts))
        return Timeline(
            project_key=reading.project.key,
            grouping=grouping,
            first_day=first,
            last_day=last,
            today=clock.today,
            timezone=clock.zone_name,
            groups=list(dict.fromkeys(p.group for p in placed)),
            rows=[replace(shown[p.id], group=p.group.key) for p in placed],
            dependencies=await _dependencies(session, rows),
            markers=await _plan_markers(reading, first, last, clock.now),
            unscheduled=[shown[r.id] for r in loose],
            truncated=more,
            unscheduled_truncated=more_loose,
            default_window=days.first is None or days.last is None,
        )

    async def row(self, session: AsyncSession, reader: User, project: str, ref: str) -> TimelineRow:
        """Issue *ref* of project *project* as a row of its timeline: dates, ``lock_version``, ``editable``.

        What the timeline's date form shows (no markers, no group, and no
        parent, assignee or version: those stay null whatever the issue holds). The same
        404 as for the project when *reader* may not read it, and a 404 for an
        issue that is not one of its issues *reader* may see, whatever the
        reason (another project's issue included).
        """
        reading = await _reading(session, reader, project)
        key = _key_of(ref)
        if key is None:
            raise NotFoundError(f"Issue '{ref[:64]}' not found")
        base = await self._base(reading, TimelineFilters())
        conditions = [*base, Issue.project_key == key[0], Issue.sequence_number == key[1]]
        rows, _more = await self._read(session, conditions, [Issue.id])
        if not rows:
            raise NotFoundError(f"Issue '{ref[:64]}' not found")
        return _row(rows[0], await _editable(session, reader, reading.project.id, rows), _NO_FACTS, ())

    @staticmethod
    async def _base(reading: _Reading, filters: TimelineFilters) -> list[ColumnElement[bool]]:
        """The conditions every row meets: the project, the reader's visibility and the filters."""
        parts: list[ColumnElement[bool] | None] = [
            Issue.project_id == reading.project.id,
            reading.readable,
            _on(
                Issue.fixed_version_id,
                await version_filter(reading.session, reading.reader, reading.project, filters.version),
            ),
            _on(Issue.sprint_id, _id_or_none(filters.sprint, "sprint")),
            await _assignee_clause(reading.session, reading.reader, filters.assignee),
            await _status_clause(reading.session, filters.status),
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


#: What a row read alone (the date form) names: no parent, assignee or version.
_NO_FACTS = GroupFacts(rows={}, version_of={}, assignee_of={}, parent_of={})


def _row(read: _Read, editable: set[int], facts: GroupFacts, markers: tuple[Marker, ...]) -> TimelineRow:
    parent = facts.parent_of.get(read.id)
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
        assignee=facts.people.get(read.assigned_to_id) if read.assigned_to_id is not None else None,
        version=facts.versions.get(read.fixed_version_id) if read.fixed_version_id is not None else None,
    )


async def _visible_parents(reading: _Reading, rows: Sequence[_Read]) -> dict[int, Named]:
    """For each row whose parent the reader may see: ``(parent id, parent)``; one query."""
    wanted = sorted({r.parent_id for r in rows if r.parent_id is not None})
    if not wanted:
        return {}
    stmt = select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.subject).where(
        id_in(Issue.id, wanted), reading.readable
    )
    seen = {
        row.id: Named(issue_ref(row.project_key, row.sequence_number), row.subject)
        for row in (await reading.session.execute(stmt)).all()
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
    """The status filter on ``issues.status_id`` alone (never on a joined ``issue_statuses``).

    Each date-index arm of :func:`~specivo.services.timeline_dates.nearest_candidates` is its own
    ``SELECT ... FROM issues``: a condition on ``issue_statuses`` there would be a cross join that
    keeps every issue.
    """
    text = (value or "").strip()
    if not text or text.lower() == STATUS_ALL:
        return None
    if text.lower() in (STATUS_OPEN, STATUS_CLOSED):
        closed = select(IssueStatus.id).where(IssueStatus.category.in_(CLOSED_CATEGORIES))
        return Issue.status_id.in_(closed) if text.lower() == STATUS_CLOSED else Issue.status_id.not_in(closed)
    return Issue.status_id == await resolve_status_filter(session, text[:100])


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


async def _reading(session: AsyncSession, reader: User, key: str) -> _Reading:
    """A read of the project *key* names, if *reader* may read its issues; else the uniform 404."""
    scope = await resolve_scope(session, reader, CalendarScope(SCOPE_PROJECT, key))
    if scope.project is None or not await has_issue_module(session, scope.project.id):
        raise project_not_found(key)
    readable = await readable_issues_clause(session, reader)
    return _Reading(session, reader, scope.project, readable, scope.with_readable(reader, readable))


async def _shown(
    reading: _Reading, rows: list[_Read], loose: list[_Read], today: date
) -> tuple[dict[int, TimelineRow], GroupFacts]:
    """Every row (scheduled or not) as shown, by id; and what grouping the scheduled rows reads.

    The parents, people and versions are the ones the reader may see, loaded
    once for every row: a row names them and its group follows them.
    """
    session, reader = reading.session, reading.reader
    every = rows + loose
    editable = await _editable(session, reader, reading.project.id, every)
    facts = GroupFacts(
        rows={r.id: Named(r.ref, r.subject) for r in rows},
        version_of={r.id: r.fixed_version_id for r in rows},
        assignee_of={r.id: r.assigned_to_id for r in rows},
        parent_of=await _visible_parents(reading, every),
        people=await row_people(session, reader, (r.assigned_to_id for r in every)),
        versions=await row_versions(session, reader, (r.fixed_version_id for r in every)),
    )
    dated = [IssueFacts(r.id, r.start_date, r.due_date, r.closed, r.fixed_version_id, r.sprint_id) for r in rows]
    markers = await issue_markers(session, reader, dated, today, readable=reading.readable)
    return {r.id: _row(r, editable, facts, markers.get(r.id, ())) for r in every}, facts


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


async def _plan_markers(reading: _Reading, first: date, last: date, now: datetime) -> list[TimelineMarker]:
    """The project's dated versions and its sprints in the window, as the agenda lists them."""
    zone = recipient_timezone(reading.reader.timezone)
    # The calendar checks the years of the UTC instants: keep them within its years in every time zone.
    since = max(day_start(first, zone), datetime(MIN_YEAR, 1, 1, tzinfo=UTC))
    until = min(day_start(last + timedelta(days=1), zone), datetime(MAX_YEAR, 12, 31, tzinfo=UTC))
    result = await CalendarService().items(
        reading.session,
        reading.reader,
        reading.scope,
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
