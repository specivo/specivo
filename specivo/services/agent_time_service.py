"""Measured agent time: the two numbers people read from AI usage entries.

Reporter records carry the active time of their bucket (``active_seconds``,
``active_spans``, ``active_time_version`` on ``ai_usage_entries``). From any
set of entries this service computes:

- **agent time**: ``SUM(active_seconds)``, the summed time of every agent
  thread (two agents working for an hour in parallel are two hours);
- **wall clock**: the length of the union of every span of the set, computed
  in SQL with ``range_agg`` over the unnested spans, so overlapping and
  touching spans (threads, sessions, tools, people) count once.

A union is not additive: the wall clock of a total is computed for the
total, never by adding the wall clocks of its groups (:meth:`AgentTimeService.grouped`
returns both).

Next to the numbers it tells how much is behind them: the measured entries,
the entries without measured time (hand-logged, or from a client that does not
measure yet; never shown as zero time), the definition versions present and
the distinct client sessions of the measured entries. Excluded entries are
never counted.

Visibility: :meth:`AgentTimeService.for_issues` applies the AI usage rules
(:meth:`AiUsageService.visible_entries_clause`) and, on top, leaves out the
entries of issues the reader cannot see, also their own, so a parent's
roll-up never counts a hidden sub-issue. The grouped form takes the caller's
conditions as they are (reports pass their visibility conditions).

Hand-logged agent time entries (``agent_logged_clause``) are estimates: they
count as agent time only on issues without any measured time in the reader's
view (:meth:`AgentTimeService.agent_logged_estimate`), and are never added to
the measured numbers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, Select, and_, distinct, exists, extract, func, not_, or_, select, true
from sqlalchemy.dialects.postgresql import TSTZMULTIRANGE, TSTZRANGE
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.services.ai_usage_service import AiUsageService, issue_subtree_ids

if TYPE_CHECKING:
    from specivo.services.agent_session_usage import ClientSession

#: The ids of the issues a view counts: a list, or a SELECT of ids (a sub-issue tree).
IssueIds = Sequence[int] | Select[Any]


@dataclass(frozen=True, slots=True)
class AgentTotals:
    """Agent time of one set of entries (a group, or a whole scope)."""

    #: Summed active seconds of the measured entries.
    active_seconds: int = 0
    #: Length of the union of their spans, in seconds.
    wall_seconds: int = 0
    #: Entries with measured time, and entries without it.
    measured_entries: int = 0
    unmeasured_entries: int = 0
    #: The definition versions present, ascending.
    versions: tuple[int, ...] = ()
    #: Distinct client sessions (``external_session_id``) of the measured entries.
    sessions: int = 0

    @property
    def measured(self) -> bool:
        """Whether any entry has measured time."""
        return self.measured_entries > 0

    @property
    def partly_measured(self) -> bool:
        """Whether entries with and without measured time are both present."""
        return self.measured_entries > 0 and self.unmeasured_entries > 0


@dataclass(frozen=True, slots=True)
class GroupedAgentTime:
    """Agent time per group and for the whole set (the total's wall clock is its own union)."""

    groups: dict[tuple[Any, ...], AgentTotals] = field(default_factory=dict)
    total: AgentTotals = field(default_factory=AgentTotals)


@dataclass(frozen=True, slots=True)
class SessionAgentTime:
    """Measured agent time of one agent session's usage in a project, as one reader may see it."""

    total: AgentTotals = field(default_factory=AgentTotals)
    #: Per issue of the entries (``None``: entries without an issue); each wall clock is its own union.
    by_issue: dict[int | None, AgentTotals] = field(default_factory=dict)
    #: The start of the first and the end of the last measured span (None without measured time).
    first_active_at: datetime | None = None
    last_active_at: datetime | None = None
    #: Whether the reader does not see every counted entry of the session (as :attr:`AgentTime.partial_view`).
    partial_view: bool = False

    @property
    def measured(self) -> bool:
        return self.total.measured

    @property
    def empty(self) -> bool:
        """No counted entry the reader may see: nothing to show."""
        return not (self.total.measured_entries or self.total.unmeasured_entries)


@dataclass(frozen=True, slots=True)
class AgentTime:
    """Agent time of an issue (or of an issue and its sub-issues) as one reader may see it."""

    active_seconds: int = 0
    wall_seconds: int = 0
    measured_entries: int = 0
    unmeasured_entries: int = 0
    versions: tuple[int, ...] = ()
    sessions: int = 0
    #: Whether the reader does not see every counted entry of the issues.
    partial_view: bool = False
    #: Hours of agent-logged time entries the reader may read (estimates).
    estimate_hours: Decimal = Decimal(0)
    #: The part of them on issues without measured time in the reader's view: counted as agent time.
    estimate_counted_hours: Decimal = Decimal(0)

    @property
    def measured(self) -> bool:
        return self.measured_entries > 0

    @property
    def partly_measured(self) -> bool:
        return self.measured_entries > 0 and self.unmeasured_entries > 0

    @property
    def estimate_counted(self) -> bool:
        """Whether some of the estimate counts as agent time (no measured time on its issue)."""
        return self.estimate_counted_hours > 0

    @property
    def empty(self) -> bool:
        """Nothing to show: no entries and no estimate."""
        return not (self.measured_entries or self.unmeasured_entries or self.estimate_hours)

    def to_cache(self) -> dict[str, Any]:
        """A JSON-safe form (:meth:`from_cache` reads it back)."""
        data = asdict(self)
        data["versions"] = list(self.versions)
        data["estimate_hours"] = str(self.estimate_hours)
        data["estimate_counted_hours"] = str(self.estimate_counted_hours)
        return data

    @classmethod
    def from_cache(cls, data: dict[str, Any]) -> AgentTime:
        return cls(
            active_seconds=int(data["active_seconds"]),
            wall_seconds=int(data["wall_seconds"]),
            measured_entries=int(data["measured_entries"]),
            unmeasured_entries=int(data["unmeasured_entries"]),
            versions=tuple(int(v) for v in data["versions"]),
            sessions=int(data["sessions"]),
            partial_view=bool(data["partial_view"]),
            estimate_hours=Decimal(str(data["estimate_hours"])),
            estimate_counted_hours=Decimal(str(data["estimate_counted_hours"])),
        )


def _measured() -> ColumnElement[bool]:
    return AiUsageEntry.active_seconds.is_not(None)


def _seconds(value: Any) -> int:
    return int(round(float(value or 0)))


def _from_entries(stmt: Select[Any], laterals: Sequence[Any]) -> Select[Any]:
    """*stmt* selecting from ``ai_usage_entries``, with each of *laterals* left-joined on true."""
    if not laterals:
        return stmt
    joined: Any = AiUsageEntry.__table__
    for lateral in laterals:
        joined = joined.outerjoin(lateral, true())
    return stmt.select_from(joined)


class AgentTimeService:
    """Sum and wall clock of measured agent time, per group and in total, and the issue views' form."""

    def __init__(self) -> None:
        self._usage = AiUsageService()

    # -- the grouped form (reports) ---------------------------------------------

    async def grouped(
        self,
        session: AsyncSession,
        conditions: Sequence[ColumnElement[bool]],
        group_by: Sequence[ColumnElement[Any]] = (),
        *,
        laterals: Sequence[Any] = (),
        with_total: bool = True,
    ) -> GroupedAgentTime:
        """Agent time of the entries matching *conditions*, per value of *group_by* and for the whole set.

        *conditions* select ``ai_usage_entries`` rows and must already hold
        the reader's visibility; excluded entries are left out here. Groups
        are keyed by the tuple of their *group_by* values. The total's wall
        clock is the union over the whole set, not the sum of the groups'.
        *laterals* are left-joined (``LEFT JOIN LATERAL ... ON true``) for
        group expressions that need them (a report's release or sprint).
        Without *with_total* the total is not computed (left empty), for a
        caller that already has it.
        """
        where = [*conditions, AiUsageEntry.excluded_at.is_(None)]
        total = await self._totals(session, where) if with_total or not group_by else AgentTotals()
        if not group_by:
            return GroupedAgentTime(
                groups={(): total} if total.measured_entries or total.unmeasured_entries else {}, total=total
            )
        labelled = [col.label(f"g{i}") for i, col in enumerate(group_by)]
        counts = await self._counts(session, where, labelled, laterals)
        walls = await self._walls(session, where, labelled, laterals)
        groups = {key: replace(totals, wall_seconds=walls.get(key, 0)) for key, totals in counts.items()}
        return GroupedAgentTime(groups=groups, total=total)

    async def totals(
        self, session: AsyncSession, conditions: Sequence[ColumnElement[bool]], *, wall: bool = True
    ) -> AgentTotals:
        """Agent time of the entries matching *conditions* (visibility included by the caller), excluded left out.

        Without *wall* the wall clock is not computed (left 0), for a caller that shows only the sum.
        """
        return await self._totals(session, [*conditions, AiUsageEntry.excluded_at.is_(None)], wall=wall)

    async def _totals(
        self, session: AsyncSession, where: list[ColumnElement[bool]], *, wall: bool = True
    ) -> AgentTotals:
        """One query: the counts and sum, and the wall clock as a scalar subquery."""
        if not wall:
            return self._row_totals((await session.execute(self._counts_query(where, []))).one(), 0)
        union = self._wall_query(where, []).scalar_subquery()
        row = (await session.execute(self._counts_query(where, []).add_columns(union))).one()
        return self._row_totals(row, 0, wall_seconds=_seconds(row[-1]))

    @staticmethod
    def _counts_query(
        where: list[ColumnElement[bool]], labelled: list[Any], laterals: Sequence[Any] = ()
    ) -> Select[Any]:
        measured = _measured()
        stmt = _from_entries(
            select(
                *labelled,
                func.coalesce(func.sum(AiUsageEntry.active_seconds), 0),
                func.count().filter(measured),
                func.count().filter(not_(measured)),
                func.count(distinct(AiUsageEntry.external_session_id)).filter(measured),
                func.array_agg(distinct(AiUsageEntry.active_time_version)).filter(measured),
            ),
            laterals,
        ).where(*where)
        if labelled:
            stmt = stmt.group_by(*labelled)
        return stmt

    @staticmethod
    def _row_totals(row: Any, offset: int, *, wall_seconds: int = 0) -> AgentTotals:
        active, measured, unmeasured, sessions, versions = row[offset : offset + 5]
        return AgentTotals(
            active_seconds=int(active or 0),
            wall_seconds=wall_seconds,
            measured_entries=int(measured or 0),
            unmeasured_entries=int(unmeasured or 0),
            versions=tuple(sorted(int(v) for v in (versions or []) if v is not None)),
            sessions=int(sessions or 0),
        )

    async def _counts(
        self,
        session: AsyncSession,
        where: list[ColumnElement[bool]],
        labelled: list[Any],
        laterals: Sequence[Any] = (),
    ) -> dict[tuple[Any, ...], AgentTotals]:
        rows = (await session.execute(self._counts_query(where, labelled, laterals))).all()
        n = len(labelled)
        return {tuple(row[:n]): self._row_totals(row, n) for row in rows}

    @staticmethod
    def _wall_query(where: list[ColumnElement[bool]], labelled: list[Any], laterals: Sequence[Any] = ()) -> Select[Any]:
        """``SUM(upper - lower)`` over ``unnest(range_agg(span))``, per group of *labelled* (one row without).

        The spans of every measured entry are unnested, merged per group by
        ``range_agg`` (overlapping and touching ranges become one) and the
        merged ranges measured.
        """
        spans = (
            _from_entries(
                select(*labelled, func.unnest(AiUsageEntry.active_spans, type_=TSTZRANGE).label("span")), laterals
            )
            .where(*where, _measured())
            .subquery("agent_time_spans")
        )
        keys = [spans.c[f"g{i}"] for i in range(len(labelled))]
        merged_range = func.unnest(func.range_agg(spans.c.span, type_=TSTZMULTIRANGE), type_=TSTZRANGE)
        merged = select(*keys, merged_range.label("merged"))
        if keys:
            merged = merged.group_by(*keys)
        merged_sq = merged.subquery("agent_time_merged")
        stamp = DateTime(timezone=True)
        length = extract(
            "epoch", func.upper(merged_sq.c.merged, type_=stamp) - func.lower(merged_sq.c.merged, type_=stamp)
        )
        out_keys = [merged_sq.c[f"g{i}"] for i in range(len(labelled))]
        stmt = select(*out_keys, func.coalesce(func.sum(length), 0))
        if out_keys:
            stmt = stmt.group_by(*out_keys)
        return stmt

    async def _walls(
        self,
        session: AsyncSession,
        where: list[ColumnElement[bool]],
        labelled: list[Any],
        laterals: Sequence[Any] = (),
    ) -> dict[tuple[Any, ...], int]:
        rows = (await session.execute(self._wall_query(where, labelled, laterals))).all()
        n = len(labelled)
        return {tuple(row[:n]): _seconds(row[n]) for row in rows}

    # -- the issue views ----------------------------------------------------------

    async def for_issue(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project,
        issue: Issue,
        *,
        include_subissues: bool = True,
        estimate: bool = True,
    ) -> AgentTime:
        """:meth:`for_issues` of *issue*, with the issues below it when *include_subissues*."""
        ids: IssueIds = issue_subtree_ids(issue.id) if include_subissues else [issue.id]
        return await self.for_issues(session, viewer, project, ids, estimate=estimate)

    async def for_issues(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project,
        issue_ids: IssueIds,
        *,
        estimate: bool = True,
    ) -> AgentTime:
        """Agent time of the entries on *issue_ids* in *project* that *viewer* may read.

        The AI usage rules decide which entries count, and entries of issues
        the viewer cannot see never do (also their own), so two readers may
        see different totals. ``partial_view`` says the AI usage rules hide
        some entries of the issues the viewer can see (:meth:`_partial_view`).
        With *estimate*, the agent-logged time entries the viewer may read
        are added as the estimate (:meth:`agent_logged_estimate`).
        """
        scope = self._issue_scope(project, issue_ids)
        rules = await self._usage.visible_entries_clause(session, viewer, project)
        issues = await self._visible_issue_ids(session, viewer, project)
        seen = [*scope, AiUsageEntry.issue_id.in_(issues)] if issues is not None else scope
        totals = await self._totals(session, [*seen, *([rules] if rules is not None else [])])
        partial = await self._partial_view(session, viewer, project, seen, rules)
        hours, counted = (Decimal(0), Decimal(0))
        if estimate:
            hours, counted = await self.agent_logged_estimate(session, viewer, project, issue_ids)
        return AgentTime(
            active_seconds=totals.active_seconds,
            wall_seconds=totals.wall_seconds,
            measured_entries=totals.measured_entries,
            unmeasured_entries=totals.unmeasured_entries,
            versions=totals.versions,
            sessions=totals.sessions,
            partial_view=partial,
            estimate_hours=hours,
            estimate_counted_hours=counted,
        )

    async def _partial_view(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project,
        seen: list[ColumnElement[bool]],
        rules: ColumnElement[bool] | None,
    ) -> bool:
        """Whether the AI usage rules hide some counted entries of the issues *viewer* can see.

        Only entries of visible issues are looked at, so the flag never tells
        that a hidden (private) sub-issue has usage. False for a viewer
        without ``view_ai_usage`` in *project* (they read their own entries
        only and learn nothing about others').
        """
        from specivo.services.permission_service import ai_usage_visibility

        if rules is None or await ai_usage_visibility(session, viewer, project) is None:
            return False
        return bool(await session.scalar(select(exists().where(*seen, not_(rules)))))

    async def for_session(
        self, session: AsyncSession, viewer: User, project: Project, agent_session: ClientSession
    ) -> SessionAgentTime:
        """Agent time of the usage entries of *agent_session*'s client session in *project* that *viewer* may read.

        *agent_session* is a connection window or an agent sessions read model
        row. An entry belongs to it as on the session's page and the Agents
        tab (``agent_session_usage.belongs_to``: by user and client session
        id only, so a session without one has none). The rules are those of :meth:`for_issues`: the AI
        usage rules decide which entries count, entries of issues the viewer
        cannot see never do (also their own); entries without an issue count.
        So for a session that worked on one issue, and on nothing else of it,
        the numbers equal that issue's Time tab (without sub-issues).

        A fixed number of queries: the totals, then, only when something is
        measured, the split by issue (counts and walls) and the span bounds,
        and the ``partial_view`` check.
        """
        from specivo.services.agent_session_usage import belongs_to

        seen: list[ColumnElement[bool]] = [
            belongs_to(agent_session),
            AiUsageEntry.project_id == project.id,
            AiUsageEntry.excluded_at.is_(None),
        ]
        issues = await self._visible_issue_ids(session, viewer, project)
        if issues is not None:
            seen.append(or_(AiUsageEntry.issue_id.is_(None), AiUsageEntry.issue_id.in_(issues)))
        rules = await self._usage.visible_entries_clause(session, viewer, project)
        where = [*seen, *([rules] if rules is not None else [])]
        total = await self._totals(session, where)
        partial = await self._partial_view(session, viewer, project, seen, rules)
        if not total.measured:
            return SessionAgentTime(total=total, partial_view=partial)
        grouped = await self.grouped(session, where, [AiUsageEntry.issue_id.expression], with_total=False)
        first, last = await self._span_bounds(session, where)
        return SessionAgentTime(
            total=total,
            by_issue={key[0]: totals for key, totals in grouped.groups.items()},
            first_active_at=first,
            last_active_at=last,
            partial_view=partial,
        )

    @staticmethod
    async def _span_bounds(
        session: AsyncSession, where: list[ColumnElement[bool]]
    ) -> tuple[datetime | None, datetime | None]:
        """The earliest span start and the latest span end of the measured entries matching *where*."""
        spans = (
            select(func.unnest(AiUsageEntry.active_spans, type_=TSTZRANGE).label("span"))
            .where(*where, _measured())
            .subquery("agent_time_bounds")
        )
        stamp = DateTime(timezone=True)
        first, last = (
            await session.execute(
                select(func.min(func.lower(spans.c.span, type_=stamp)), func.max(func.upper(spans.c.span, type_=stamp)))
            )
        ).one()
        return first, last

    async def agent_logged_estimate(
        self, session: AsyncSession, viewer: User, project: Project, issue_ids: IssueIds
    ) -> tuple[Decimal, Decimal]:
        """``(hours, counted hours)`` of the agent-logged time entries on *issue_ids* that *viewer* may read.

        Agent-logged: :func:`~specivo.services.time_entry_service.agent_logged_clause`.
        The time-entry rules decide which entries the viewer reads (none
        without ``view_time_entries``), and entries of issues they cannot see
        are left out. An entry's hours count as agent time only when its issue
        has no measured time the viewer can see (measured wins per issue).
        """
        from specivo.services.time_entry_service import TimeEntryService, agent_logged_clause

        conditions: list[ColumnElement[bool]] = [
            TimeEntry.project_id == project.id,
            TimeEntry.issue_id.in_(issue_ids),
            agent_logged_clause(),
        ]
        visible = await TimeEntryService().visible_entries_clause(session, viewer, project)
        if visible is not None:
            conditions.append(visible)
        issues = await self._visible_issue_ids(session, viewer, project)
        if issues is not None:
            conditions.append(TimeEntry.issue_id.in_(issues))
        scope = self._issue_scope(project, issue_ids)
        readable = await self._readable(session, viewer, project)
        measured_issues = select(AiUsageEntry.issue_id).where(*scope, *readable, _measured())
        stmt = select(
            func.coalesce(func.sum(TimeEntry.hours), 0),
            func.coalesce(func.sum(TimeEntry.hours).filter(TimeEntry.issue_id.not_in(measured_issues)), 0),
        ).where(*conditions)
        hours, counted = (await session.execute(stmt)).one()
        return Decimal(str(hours)), Decimal(str(counted))

    async def estimate_where_unmeasured(
        self,
        session: AsyncSession,
        time_conditions: Sequence[ColumnElement[bool]],
        usage_conditions: Sequence[ColumnElement[bool]],
    ) -> tuple[Decimal, Decimal]:
        """``(hours, counted hours)`` of the agent-logged time entries matching *time_conditions*.

        The form of :meth:`agent_logged_estimate` for a range of several
        projects (the dashboard). *time_conditions* select ``time_entries``
        rows and hold the reader's time-entry visibility; *usage_conditions*
        select the ``ai_usage_entries`` that decide what is measured, with the
        reader's AI usage visibility. An entry's hours count as agent time
        when its issue has no measured entry among them, and an entry without
        an issue when its project has none: measured time wins, never added to.
        """
        from specivo.services.time_entry_service import agent_logged_clause

        measured = [*usage_conditions, AiUsageEntry.excluded_at.is_(None), _measured()]
        measured_issues = select(AiUsageEntry.issue_id).where(*measured, AiUsageEntry.issue_id.is_not(None))
        measured_projects = select(AiUsageEntry.project_id).where(*measured, AiUsageEntry.project_id.is_not(None))
        counted = or_(
            and_(TimeEntry.issue_id.is_not(None), TimeEntry.issue_id.not_in(measured_issues)),
            and_(TimeEntry.issue_id.is_(None), TimeEntry.project_id.not_in(measured_projects)),
        )
        stmt = select(
            func.coalesce(func.sum(TimeEntry.hours), 0),
            func.coalesce(func.sum(TimeEntry.hours).filter(counted), 0),
        ).where(agent_logged_clause(), *time_conditions)
        hours, counted_hours = (await session.execute(stmt)).one()
        return Decimal(str(hours)), Decimal(str(counted_hours))

    @staticmethod
    def _issue_scope(project: Project, issue_ids: IssueIds) -> list[ColumnElement[bool]]:
        """The counted entries of *issue_ids* in *project*, whoever may read them."""
        return [
            AiUsageEntry.project_id == project.id,
            AiUsageEntry.issue_id.in_(issue_ids),
            AiUsageEntry.excluded_at.is_(None),
        ]

    async def _readable(self, session: AsyncSession, viewer: User, project: Project) -> list[ColumnElement[bool]]:
        """What *viewer* may read: the AI usage rules, and only entries of issues they can see."""
        out: list[ColumnElement[bool]] = []
        visible = await self._usage.visible_entries_clause(session, viewer, project)
        if visible is not None:
            out.append(visible)
        issues = await self._visible_issue_ids(session, viewer, project)
        if issues is not None:
            out.append(AiUsageEntry.issue_id.in_(issues))
        return out

    @staticmethod
    async def _visible_issue_ids(session: AsyncSession, viewer: User, project: Project) -> Select[Any] | None:
        """The ids of *project*'s issues *viewer* may see (None: every issue)."""
        from specivo.services.issue_service import IssueService

        clause = await IssueService().project_visible_issues_clause(session, viewer, project)
        if clause is None:
            return None
        return select(Issue.id).where(Issue.project_id == project.id, clause)
