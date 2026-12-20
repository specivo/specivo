"""Time entry service — CRUD for time entries and timer operations.

Which time entries a user may read is decided here, in
``visible_entries_clause`` (one project) and ``visible_entries_clause_any``
(across projects), from the roles ``permission_service.get_user_roles``
resolves that grant ``view_time_entries``. Every reader goes through one of
them: the project list (web and REST), a single entry, the issue's time tab
and its logged-time sum, a version's logged-time sum, the billing report and
the dashboard's agent feed. Both also hide an entry logged on an issue the
reader cannot see (``IssueService``), unless the reader logged it, so lists
and sums never reveal work on hidden issues.

Who may write is decided here too: ``require_can_log`` (``log_time``) for
every new entry written on a user's behalf, timers included, and
``can_edit`` (``manage_time_entries``, or one's own entry with ``log_time``)
for edits and deletes; an agent working for a person needs that person to
pass both too (``agent_write_guard``). ``create`` itself checks nothing, because the
importer writes entries for their original authors.

How an entry was written is the writer's to say: every write takes a
``TimeEntryOrigin`` (source, API key, agent session), stored at insert and
never changed by an edit. ``agent_logged_clause`` is the one SQL definition of
an agent-logged entry; spent-hour sums keep those hours apart from people's
(``HoursSplit``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from fastapi import Request
from sqlalchemy import and_, false, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.role import TIME_ENTRIES_VISIBILITY_OWN
from specivo.models.time_entry import (
    AGENT_TIME_ENTRY_SOURCES,
    TIME_ENTRY_SOURCE_API,
    TIME_ENTRY_SOURCE_COMMIT,
    TIME_ENTRY_SOURCE_IMPORT,
    TIME_ENTRY_SOURCE_MANUAL,
    ActiveTimer,
    TimeEntry,
    TimeEntryActivity,
)
from specivo.models.user import User
from specivo.schemas.time_entry import TimeEntryCreate, TimeEntryUpdate
from specivo.services import agent_write_guard
from specivo.services.api_key_scope import acts_as_admin, admin_reaches, project_in_scope, scope_clause

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Timer calculation helper (module-level for unit testing)
# ---------------------------------------------------------------------------

_MAX_TIMER_HOURS: Decimal | None = None


def _get_max_timer_hours() -> Decimal:
    global _MAX_TIMER_HOURS
    if _MAX_TIMER_HOURS is None:
        _MAX_TIMER_HOURS = Decimal(str(get_settings().timer_max_hours))
    return _MAX_TIMER_HOURS


def _compute_elapsed_hours(started_at: datetime, now: datetime) -> Decimal:
    """Compute elapsed hours between two datetimes.

    Caps at 12 hours for overnight protection.
    Returns Decimal with 2 decimal places.
    """
    elapsed_seconds = (now - started_at).total_seconds()
    raw_hours = Decimal(str(elapsed_seconds)) / Decimal("3600")
    hours = raw_hours.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if hours > _get_max_timer_hours():
        return _get_max_timer_hours()

    return hours


@dataclass(frozen=True, slots=True)
class TimeEntryOrigin:
    """How a time entry is being written: its ``source`` and the API key and agent session it comes through.

    The writer decides: a timer started over MCP and stopped in the web UI is
    ``manual``, one started in the UI and stopped over MCP is ``mcp``.
    """

    source: str = TIME_ENTRY_SOURCE_MANUAL
    api_key_id: int | None = None
    agent_session_id: int | None = None

    @classmethod
    def from_request(cls, request: Request | None) -> TimeEntryOrigin:
        """The origin of a REST call: ``api`` with its key and agent session under an API key, else ``manual``.

        ``get_current_user`` sets ``request.state.api_key_id`` (and
        ``agent_session_id`` when the call opened or extended one) for API key
        authentication only; a cookie or JWT session is the web UI.
        """
        state = getattr(request, "state", None)
        api_key_id = getattr(state, "api_key_id", None)
        if api_key_id is None:
            return MANUAL_ORIGIN
        return cls(TIME_ENTRY_SOURCE_API, api_key_id, getattr(state, "agent_session_id", None))


MANUAL_ORIGIN = TimeEntryOrigin()
IMPORT_ORIGIN = TimeEntryOrigin(TIME_ENTRY_SOURCE_IMPORT)
#: Time logged by a commit message: the committer's own hours, or an agent's when a service account committed.
COMMIT_ORIGIN = TimeEntryOrigin(TIME_ENTRY_SOURCE_COMMIT)


def agent_logged_clause() -> ColumnElement[bool]:
    """SQL for "an agent logged this entry": source ``api`` or ``mcp``, or a service account's entry not imported.

    Imported entries stay people's hours even when they belong to the import
    service account: they are the source tracker's history. The service
    account part covers entries written before ``source`` existed.

    The single SQL definition (``TimeEntry.is_agent_logged`` is the Python
    one); every sum that separates people's hours from agents' uses it.
    """
    return or_(
        TimeEntry.source.in_(AGENT_TIME_ENTRY_SOURCES),
        and_(
            TimeEntry.source != TIME_ENTRY_SOURCE_IMPORT,
            TimeEntry.user_id.in_(select(User.id).where(User.is_service_account.is_(True))),
        ),
    )


#: The values of the "logged by" filter.
LOGGED_BY_VALUES: tuple[str, ...] = ("people", "agents")


def logged_by_clause(logged_by: str | None) -> ColumnElement[bool] | None:
    """The filter for *logged_by*: ``people`` (not agent-logged), ``agents`` (agent-logged), else None (everyone)."""
    if logged_by == "agents":
        return agent_logged_clause()
    if logged_by == "people":
        return not_(agent_logged_clause())
    return None


@dataclass(frozen=True, slots=True)
class HoursSplit:
    """Hours of a set of time entries: people's (spent hours) and agent-logged ones, never added together in views."""

    people: Decimal = Decimal(0)
    agents: Decimal = Decimal(0)

    @property
    def total(self) -> Decimal:
        return self.people + self.agents


def split_hours_columns() -> tuple[ColumnElement[Decimal], ColumnElement[Decimal]]:
    """``(people, agents)`` SUM columns over ``TimeEntry.hours`` for a SELECT that reads time entries."""
    agent = agent_logged_clause()
    people = func.coalesce(func.sum(TimeEntry.hours).filter(not_(agent)), 0)
    agents = func.coalesce(func.sum(TimeEntry.hours).filter(agent), 0)
    return people, agents


@dataclass(frozen=True, slots=True)
class TimerSummary:
    """What the page header shows of a user's running timer.

    ``issue_key`` is set whenever the timer runs on an issue; ``subject`` only
    while the user can still see that issue.
    """

    project_key: str
    issue_id: int | None
    issue_key: str | None
    subject: str | None
    started_at: datetime
    elapsed_seconds: int


@dataclass(frozen=True, slots=True)
class ReplacedTimer:
    """The timer that was running when another one was started.

    ``entry`` is the time entry its time was logged as, or None when the user
    could no longer log time where it ran and it was discarded instead.
    ``issue_key`` is set whenever it ran on an issue, as in ``TimerSummary``:
    it was the user's own timer.
    """

    project_id: int
    project_key: str
    issue_id: int | None
    issue_key: str | None
    entry: TimeEntry | None


# ---------------------------------------------------------------------------
# Service class
# ---------------------------------------------------------------------------


def _own_entries(reader: User, user: User) -> ColumnElement[bool]:
    """The entries that count as *reader*'s own when *user* reads (``issue_read_rule.for_both``).

    For the person an agent works for, the agent's entries logged for that
    person count too (``on_behalf_of_id``), never those it logged for someone
    it worked for before.
    """
    if reader.id == user.id:
        return TimeEntry.user_id == reader.id
    return or_(
        TimeEntry.user_id == reader.id,
        and_(TimeEntry.user_id == user.id, TimeEntry.on_behalf_of_id == reader.id),
    )


class TimeEntryService:
    """Service layer for time entry and timer operations."""

    # -------------------------------------------------------------------
    # Visibility
    # -------------------------------------------------------------------

    async def visible_entries_clause(
        self, session: AsyncSession, user: User, project: Project
    ) -> ColumnElement[bool] | None:
        """Return the predicate limiting *project*'s time entries to those *user* may read, or None.

        None means every entry (admins, or a role granting
        ``view_time_entries`` with ``time_entries_visibility = 'all'``); the
        user's own entries when every such role is ``'own'``; and nothing at
        all without ``view_time_entries``. Reaching the project is the
        caller's job (``ProjectService.require_project_access``). An agent
        working for a person reads an entry only when the person may too,
        each by this whole rule (``issue_read_rule.for_both``): the person's
        own entry on an issue she cannot see stays hers to read.
        """
        from specivo.services import issue_read_rule

        async def rule(reader: User) -> ColumnElement[bool] | None:
            return await self._entries_clause(session, reader, project, _own_entries(reader, user))

        return await issue_read_rule.for_both(session, user, rule)

    async def _entries_clause(
        self, session: AsyncSession, user: User, project: Project, own: ColumnElement[bool]
    ) -> ColumnElement[bool] | None:
        """:meth:`visible_entries_clause` for *user* alone, the entries matching *own* counting as *user*'s own."""
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import time_entries_visibility

        visibility = await time_entries_visibility(session, user, project)
        if visibility is None:
            return false()
        if visibility == TIME_ENTRIES_VISIBILITY_OWN:
            return own
        issues = await IssueService().project_visible_issues_clause(session, user, project, bind=False)
        if issues is not None:
            issues = and_(Issue.project_id == project.id, issues)
        return self._issue_visible_clause(user, issues, own)

    @staticmethod
    def _issue_visible_clause(
        user: User, issues: ColumnElement[bool] | None, own: ColumnElement[bool]
    ) -> ColumnElement[bool] | None:
        """Return the predicate keeping entries without an issue, on an issue matching *issues*, or by *user*.

        *issues* is an issue visibility predicate (None: every issue). The
        author of an entry always reads it: they logged the time, so the issue
        was visible to them then.

        The issue is looked up per entry (``EXISTS`` on the issue's id), not
        matched against the list of every visible issue: inside the ``OR``,
        ``issue_id IN (SELECT ...)`` is a subplan PostgreSQL hashes only while
        the list fits ``work_mem``, and otherwise scans for every entry (with
        600,000 issues, minutes for a sum over a project's entries).
        """
        if issues is None:
            return None
        on_visible_issue = (
            select(Issue.id).where(Issue.id == TimeEntry.issue_id, issues).correlate_except(Issue).exists()
        )
        visible: list[ColumnElement[bool]] = [TimeEntry.issue_id.is_(None), on_visible_issue]
        if not user.is_anonymous:
            visible.append(own)
        return or_(*visible)

    async def visible_entries_clause_any(self, session: AsyncSession, user: User) -> ColumnElement[bool] | None:
        """Return the cross-project form of ``visible_entries_clause`` (admins too get the issue-visibility part).

        Mirrors ``get_user_roles`` + ``best_time_entries_visibility`` in SQL,
        the way ``IssueService.visible_issues_clause`` does for issues: only
        roles granting ``view_time_entries`` count. A project the user is a
        member of shows every entry or only the user's own, following those
        membership roles; a public project without a membership follows the
        Non member role the same way. Any other project shows nothing. It is
        an allow-list by project, but callers should still limit the query to
        projects the user can reach. An entry on an issue the user cannot see
        (``IssueService.visible_issues_clause``) is left out unless the user
        logged it. Everyone is narrowed to the authenticating API key's project
        limit (``specivo.services.api_key_scope``); an agent to what its person
        reads too, as in :meth:`visible_entries_clause`.
        """
        from specivo.services import issue_read_rule
        from specivo.services.issue_service import IssueService

        async def rule(reader: User) -> ColumnElement[bool] | None:
            owned = _own_entries(reader, user)
            clause = await self._visible_entries_clause_any(session, reader, owned)
            # Administrators too: an entry on an issue of a project with issue tracking off stays hidden.
            issues = await IssueService().visible_issues_clause(session, reader, bind=False)
            visible = self._issue_visible_clause(reader, issues, owned)
            if clause is None:
                return visible
            return clause if visible is None else and_(clause, visible)

        clause = await issue_read_rule.for_both(session, user, rule)
        limit = scope_clause(TimeEntry.project_id)
        if limit is None:
            return clause
        return limit if clause is None else and_(clause, limit)

    async def _visible_entries_clause_any(
        self, session: AsyncSession, user: User, own: ColumnElement[bool]
    ) -> ColumnElement[bool] | None:
        """``visible_entries_clause_any`` before the API key project limit is applied (*own*: *user*'s own entries)."""
        if acts_as_admin(user):
            return None
        if user.is_anonymous:
            return false()

        from specivo.services.permission_service import Permission, entry_visibility_projects

        projects = await entry_visibility_projects(
            session, user, Permission.VIEW_TIME_ENTRIES, "time_entries_visibility"
        )
        return projects.clause(TimeEntry.project_id, own=own)

    async def get_visible(self, session: AsyncSession, entry_id: int, user: User) -> TimeEntry:
        """Return time entry *entry_id* if *user* may read it, else raise ``NotFoundError``.

        404 rather than 403 for an entry in an unreachable project, in a
        project where the user lacks ``view_time_entries``, or outside the
        user's visibility (an entry on an issue they cannot see included), so
        entry ids cannot be probed.
        """
        from specivo.services.project_service import ProjectService

        entry = await self.get_by_id(session, entry_id)
        project = await session.get(Project, entry.project_id)
        if project is None:
            raise NotFoundError(f"Time entry {entry_id} not found")
        try:
            await ProjectService().require_project_access(session, project, user)
        except NotFoundError:
            raise NotFoundError(f"Time entry {entry_id} not found") from None
        visible = await self.visible_entries_clause(session, user, project)
        if visible is not None:
            found = await session.scalar(select(TimeEntry.id).where(TimeEntry.id == entry_id, visible))
            if found is None:
                raise NotFoundError(f"Time entry {entry_id} not found")
        return entry

    # -------------------------------------------------------------------
    # Permissions to write
    # -------------------------------------------------------------------

    async def require_can_log(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        issue_id: int | None = None,
        *,
        request: Request | None = None,
    ) -> None:
        """Raise unless *user* may log time in *project*, against *issue_id* when given.

        - ``NotFoundError`` (404) for a project the user cannot reach, and for
          an issue that does not exist or that the user cannot see;
        - ``PermissionDeniedError`` (403) without ``log_time`` there;
        - ``ValidationError`` (422) for an issue of another project.

        Every way of writing a time entry on a user's behalf goes through it:
        the REST and MCP create, starting and stopping a timer, and a
        commit's ``KEY-1 @2h``. Last, an agent working for a person needs
        that person to be able to log there too (``agent_write_guard``, 403
        ``on_behalf_of_not_permitted``).
        """
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, check_permission
        from specivo.services.project_service import ProjectService

        await ProjectService().require_project_access(session, project, user)
        if not await check_permission(user, project.id, Permission.LOG_TIME, session, request=request):
            raise PermissionDeniedError(f"Permission '{Permission.LOG_TIME}' denied for this project")
        if issue_id is not None:
            issue = await IssueService().get_by_id(session, issue_id, user=user)
            if issue.project_id != project.id:
                raise ValidationError(message="The issue belongs to another project", field="issue_id")
        await agent_write_guard.time_entry_log(session, user, project.id, issue_id)

    async def can_edit(self, session: AsyncSession, user: User, entry: TimeEntry) -> bool:
        """Return whether *user* may edit or delete *entry*.

        Admins and holders of ``manage_time_entries`` may change any entry in
        the project; anyone else only their own, and only while they hold
        ``log_time`` there. Whether the entry is visible at all is checked
        first by ``get_visible``.
        """
        from specivo.services.permission_service import Permission, check_permission

        if admin_reaches(user, entry.project_id):
            return True
        if await check_permission(user, entry.project_id, Permission.MANAGE_TIME_ENTRIES, session):
            return True
        return entry.user_id == user.id and await check_permission(user, entry.project_id, Permission.LOG_TIME, session)

    async def list_for_issue(
        self, session: AsyncSession, issue_id: int, project: Project, user: User
    ) -> list[TimeEntry]:
        """Return the time entries logged on *issue_id* that *user* may read, newest first."""
        stmt = (
            select(TimeEntry)
            .where(TimeEntry.issue_id == issue_id)
            .options(
                selectinload(TimeEntry.user),
                selectinload(TimeEntry.activity),
                selectinload(TimeEntry.agent_session),
            )
            .order_by(TimeEntry.spent_on.desc(), TimeEntry.id.desc())
        )
        clause = await self.visible_entries_clause(session, user, project)
        if clause is not None:
            stmt = stmt.where(clause)
        return list((await session.execute(stmt)).scalars().all())

    async def sum_hours_for_issues(
        self, session: AsyncSession, issue_ids: list[int], project: Project, user: User
    ) -> HoursSplit:
        """Return the hours logged on *issue_ids* (all in *project*) that *user* may read, people's and agents'."""
        if not issue_ids:
            return HoursSplit()
        stmt = select(*split_hours_columns()).where(TimeEntry.issue_id.in_(issue_ids))
        clause = await self.visible_entries_clause(session, user, project)
        if clause is not None:
            stmt = stmt.where(clause)
        people, agents = (await session.execute(stmt)).one()
        return HoursSplit(Decimal(str(people)), Decimal(str(agents)))

    # -------------------------------------------------------------------
    # Time entry CRUD
    # -------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        project_id: int,
        data: TimeEntryCreate,
        user: User,
        *,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
        allow_inactive_activity: bool = False,
    ) -> TimeEntry:
        """Create a time entry written the way *origin* says.

        The activity must exist and, unless *allow_inactive_activity*, be
        active. Only the importer passes that flag: time a source logged
        against an activity it has since retired is still somebody's time.
        """
        activity = await session.get(TimeEntryActivity, data.activity_id)
        if activity is None or (not activity.active and not allow_inactive_activity):
            raise ValidationError(
                message=f"Activity {data.activity_id} not found or inactive",
                field="activity_id",
            )

        entry = TimeEntry(
            project_id=project_id,
            issue_id=data.issue_id,
            user_id=user.id,
            activity_id=data.activity_id,
            hours=data.hours,
            comments=data.comments,
            spent_on=data.spent_on,
            is_billable=data.is_billable,
            source=origin.source,
            api_key_id=origin.api_key_id,
            agent_session_id=origin.agent_session_id,
        )
        session.add(entry)
        await session.flush()
        await session.refresh(entry)
        return entry

    async def get_by_id(self, session: AsyncSession, entry_id: int) -> TimeEntry:
        """Get a time entry by ID with relationships loaded."""
        stmt = (
            select(TimeEntry)
            .where(TimeEntry.id == entry_id)
            .options(
                selectinload(TimeEntry.user),
                selectinload(TimeEntry.activity),
                selectinload(TimeEntry.agent_session),
            )
        )
        result = await session.execute(stmt)
        entry = result.scalar_one_or_none()
        if entry is None:
            raise NotFoundError(f"Time entry {entry_id} not found")
        return entry

    async def scope_conditions(
        self, session: AsyncSession, viewer: User, project: Project | None
    ) -> list[ColumnElement[bool]]:
        """WHERE conditions keeping the time entries *viewer* may read: of *project*, or of every project (None).

        Without a project, entries are limited to the projects the viewer can
        reach (``ProjectService.accessible_projects_clause``) and then to
        ``visible_entries_clause_any``; with one, to ``visible_entries_clause``.
        """
        from specivo.services.project_service import ProjectService

        if project is not None:
            conditions: list[ColumnElement[bool]] = [TimeEntry.project_id == project.id]
            visible = await self.visible_entries_clause(session, viewer, project)
        else:
            conditions = []
            accessible = await ProjectService().accessible_projects_clause(session, viewer)
            if accessible is not None:
                conditions.append(TimeEntry.project_id.in_(select(Project.id).where(accessible)))
            visible = await self.visible_entries_clause_any(session, viewer)
        if visible is not None:
            conditions.append(visible)
        return conditions

    async def list_entries(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None = None,
        user_id: int | None = None,
        issue_id: int | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        logged_by: str | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> tuple[list[TimeEntry], int, HoursSplit]:
        """A page of the time entries *viewer* may read, newest first, their count and their hours.

        *project* None lists every project the viewer can read time entries
        of. *logged_by* (``people`` or ``agents``) keeps only the entries
        people or agents logged (``logged_by_clause``). The count and the
        hours cover every matching entry, not the page; the hours are split
        into people's and agents'. Entries come with their user, activity,
        project, issue and agent session loaded.
        """
        conditions = await self.scope_conditions(session, viewer, project)
        if user_id is not None:
            conditions.append(TimeEntry.user_id == user_id)
        if issue_id is not None:
            conditions.append(TimeEntry.issue_id == issue_id)
        if from_date is not None:
            conditions.append(TimeEntry.spent_on >= from_date)
        if to_date is not None:
            conditions.append(TimeEntry.spent_on <= to_date)
        by = logged_by_clause(logged_by)
        if by is not None:
            conditions.append(by)
        total, people, agents = (
            await session.execute(
                select(func.count(), *split_hours_columns()).select_from(TimeEntry).where(*conditions)
            )
        ).one()
        if not total:
            return [], 0, HoursSplit()
        stmt = (
            select(TimeEntry)
            .where(*conditions)
            .options(
                selectinload(TimeEntry.user),
                selectinload(TimeEntry.activity),
                selectinload(TimeEntry.project),
                selectinload(TimeEntry.issue),
                selectinload(TimeEntry.agent_session),
            )
            .order_by(TimeEntry.spent_on.desc(), TimeEntry.id.desc())
            .offset(offset)
            .limit(limit)
        )
        entries = list((await session.execute(stmt)).scalars().all())
        return entries, int(total), HoursSplit(Decimal(people), Decimal(agents))

    async def search_people(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        query: str = "",
        *,
        user_id: int | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> list[User]:
        """The people with time entries *viewer* may read (in *project*, or anywhere), for the user filter.

        *query* matches login or display name (case-insensitive); *user_id*
        picks one person, so a filter chip never names someone the list would
        not offer.
        """
        conditions = await self.scope_conditions(session, viewer, project)
        stmt = select(User).where(User.id.in_(select(TimeEntry.user_id).where(*conditions)))
        if user_id is not None:
            stmt = stmt.where(User.id == user_id)
        q = query.strip()
        if q:
            pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            stmt = stmt.where(
                or_(User.login.ilike(pattern, escape="\\"), User.display_name.ilike(pattern, escape="\\"))
            )
        display = func.lower(func.coalesce(func.nullif(User.display_name, ""), User.login))
        stmt = stmt.order_by(display, User.id).offset(offset).limit(limit)
        return list((await session.execute(stmt)).scalars().all())

    async def time_projects(self, session: AsyncSession, viewer: User, query: str = "") -> list[Project]:
        """The projects *viewer* can reach and read time entries of, by name; *query* matches name or key."""
        from specivo.services.permission_service import Permission, projects_granting
        from specivo.services.project_service import ProjectService

        stmt = select(Project).order_by(func.lower(Project.name), Project.id)
        accessible = await ProjectService().accessible_projects_clause(session, viewer)
        if accessible is not None:
            stmt = stmt.where(accessible)
        q = query.strip()
        if q:
            pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            stmt = stmt.where(or_(Project.name.ilike(pattern, escape="\\"), Project.key.ilike(pattern, escape="\\")))
        projects = list((await session.execute(stmt)).scalars().all())
        if acts_as_admin(viewer) or not projects:
            return projects
        granted = await projects_granting(session, viewer, projects, Permission.VIEW_TIME_ENTRIES)
        return [p for p in projects if p.id in granted]

    async def list_for_project(
        self,
        session: AsyncSession,
        project: Project,
        viewer: User,
        *,
        user_id: int | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        source: str | None = None,
        agent_logged: bool | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> tuple[list[TimeEntry], int]:
        """List the time entries of *project* that *viewer* may read, with optional filters.

        *source* keeps one source; *agent_logged* True keeps the agent-logged
        entries, False the people's (``agent_logged_clause``).
        """
        base = select(TimeEntry).where(TimeEntry.project_id == project.id)
        count_base = select(func.count()).select_from(TimeEntry).where(TimeEntry.project_id == project.id)

        if source is not None:
            base = base.where(TimeEntry.source == source)
            count_base = count_base.where(TimeEntry.source == source)

        if agent_logged is not None:
            by = agent_logged_clause() if agent_logged else not_(agent_logged_clause())
            base = base.where(by)
            count_base = count_base.where(by)

        visible = await self.visible_entries_clause(session, viewer, project)
        if visible is not None:
            base = base.where(visible)
            count_base = count_base.where(visible)

        if user_id is not None:
            base = base.where(TimeEntry.user_id == user_id)
            count_base = count_base.where(TimeEntry.user_id == user_id)

        if from_date is not None:
            base = base.where(TimeEntry.spent_on >= from_date)
            count_base = count_base.where(TimeEntry.spent_on >= from_date)

        if to_date is not None:
            base = base.where(TimeEntry.spent_on <= to_date)
            count_base = count_base.where(TimeEntry.spent_on <= to_date)

        total = (await session.execute(count_base)).scalar_one()

        stmt = (
            base.options(
                selectinload(TimeEntry.user),
                selectinload(TimeEntry.activity),
                selectinload(TimeEntry.agent_session),
            )
            .order_by(TimeEntry.spent_on.desc(), TimeEntry.id.desc())
            .offset(offset)
            .limit(limit)
        )
        entries = (await session.execute(stmt)).scalars().all()
        return list(entries), total

    async def update(
        self,
        session: AsyncSession,
        entry: TimeEntry,
        data: TimeEntryUpdate,
        user: User,
    ) -> TimeEntry:
        """Update a time entry; see ``can_edit`` for who may, and ``agent_write_guard.time_entry_edit`` for an agent."""
        if not await self.can_edit(session, user, entry):
            raise PermissionDeniedError("You do not have permission to edit this time entry")
        await agent_write_guard.time_entry_edit(session, user, entry)

        if data.activity_id is not None:
            activity = await session.get(TimeEntryActivity, data.activity_id)
            if activity is None or not activity.active:
                raise ValidationError(
                    message=f"Activity {data.activity_id} not found or inactive",
                    field="activity_id",
                )
            entry.activity_id = data.activity_id

        if data.hours is not None:
            entry.hours = data.hours
        if data.comments is not None:
            entry.comments = data.comments
        if data.spent_on is not None:
            entry.spent_on = data.spent_on
        if data.is_billable is not None:
            entry.is_billable = data.is_billable

        session.add(entry)
        await session.flush()
        await session.refresh(entry)
        return entry

    async def delete(
        self,
        session: AsyncSession,
        entry: TimeEntry,
        user: User,
    ) -> None:
        """Delete a time entry; see ``can_edit`` for who may, and ``agent_write_guard.time_entry_edit`` for an agent."""
        if not await self.can_edit(session, user, entry):
            raise PermissionDeniedError("You do not have permission to delete this time entry")
        await agent_write_guard.time_entry_edit(session, user, entry)

        await session.delete(entry)
        await session.flush()

    # -------------------------------------------------------------------
    # Activities
    # -------------------------------------------------------------------

    async def list_activities(self, session: AsyncSession) -> list[TimeEntryActivity]:
        """List all active time entry activities."""
        stmt = select(TimeEntryActivity).where(TimeEntryActivity.active.is_(True)).order_by(TimeEntryActivity.position)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    # -------------------------------------------------------------------
    # Timer operations
    # -------------------------------------------------------------------

    async def get_current_timer(self, session: AsyncSession, user: User) -> ActiveTimer | None:
        """Get the current active timer for the user.

        A timer running in a project outside the authenticating API key's
        project limit is not reported.
        """
        timer = await self._get_timer_row(session, user)
        if timer is not None and not project_in_scope(timer.project_id):
            return None
        return timer

    async def timer_summary(self, session: AsyncSession, user: User) -> TimerSummary | None:
        """Return what the page header shows of *user*'s running timer, or None.

        One query loads the timer with its project and issue. The issue's
        subject is left out when the user can no longer see the issue
        (``IssueService.is_visible``, which needs the user's roles there: one
        more query unless they are cached already); its key stays, since the
        user started the timer there. A timer outside the authenticating API
        key's project limit is not reported, as in ``get_current_timer``.
        """
        if user.is_anonymous:
            return None
        stmt = (
            select(ActiveTimer.started_at, Project, Issue)
            .select_from(ActiveTimer)
            .join(Project, Project.id == ActiveTimer.project_id)
            .outerjoin(Issue, Issue.id == ActiveTimer.issue_id)
            .where(ActiveTimer.user_id == user.id)
        )
        row = (await session.execute(stmt)).first()
        if row is None:
            return None
        started_at, project, issue = row
        if not project_in_scope(project.id):
            return None

        issue_key: str | None = None
        subject: str | None = None
        if issue is not None:
            from specivo.services.issue_service import IssueService

            issue_key = issue.display_key
            if await IssueService().is_visible(session, issue, user):
                subject = issue.subject

        elapsed = int((utcnow() - started_at).total_seconds())
        return TimerSummary(
            project_key=project.key,
            issue_id=issue.id if issue is not None else None,
            issue_key=issue_key,
            subject=subject,
            started_at=started_at,
            elapsed_seconds=max(0, elapsed),
        )

    async def _get_timer_row(self, session: AsyncSession, user: User) -> ActiveTimer | None:
        stmt = select(ActiveTimer).where(ActiveTimer.user_id == user.id)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    async def start_timer(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
        issue_id: int | None = None,
        comments: str | None = None,
        *,
        request: Request | None = None,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> ActiveTimer:
        """Start a timer on *project_id* (and *issue_id*). Auto-stops existing timer if any.

        The user must be able to log time there (``require_can_log``). A
        running timer is stopped first and its time logged (written the way
        *origin* says, since this call stops it), unless the user may no
        longer log time where it runs; then it is discarded.
        ``start_timer_replacing`` also says which of the two happened.
        """
        timer, _replaced = await self.start_timer_replacing(
            session, user, project_id, issue_id, comments, request=request, origin=origin
        )
        return timer

    async def start_timer_replacing(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
        issue_id: int | None = None,
        comments: str | None = None,
        *,
        request: Request | None = None,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> tuple[ActiveTimer, ReplacedTimer | None]:
        """``start_timer``, also returning what became of the timer that was running, if any."""
        project = await session.get(Project, project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} not found")
        await self.require_can_log(session, user, project, issue_id, request=request)

        existing = await self._get_timer_row(session, user)
        if existing is not None and not project_in_scope(existing.project_id):
            # Neither stop nor discard a timer this key cannot reach.
            raise PermissionDeniedError(
                "A timer is already running in a project this API key cannot reach; stop it there first."
            )
        replaced: ReplacedTimer | None = None
        if existing is not None:
            old_project = await session.get(Project, existing.project_id)
            old_issue = await session.get(Issue, existing.issue_id) if existing.issue_id is not None else None
            old_project_id, old_issue_id = existing.project_id, existing.issue_id
            entry: TimeEntry | None = None
            if await self._timer_still_allowed(session, user, existing):
                entry = await self._stop_timer_internal(session, user, existing, origin=origin)
            else:
                await session.delete(existing)
                await session.flush()
            replaced = ReplacedTimer(
                project_id=old_project_id,
                project_key=old_project.key if old_project is not None else str(old_project_id),
                issue_id=old_issue_id,
                issue_key=old_issue.display_key if old_issue is not None else None,
                entry=entry,
            )

        timer = ActiveTimer(
            user_id=user.id,
            project_id=project_id,
            issue_id=issue_id,
            started_at=utcnow(),
            comments=comments,
        )
        session.add(timer)
        await session.flush()
        await session.refresh(timer)
        return timer, replaced

    async def stop_timer(
        self,
        session: AsyncSession,
        user: User,
        activity_id: int,
        comments: str | None = None,
        *,
        request: Request | None = None,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> TimeEntry:
        """Stop the current timer and create a time entry written the way *origin* says.

        *comments*, when given, replace the comment the timer was started with.
        The stopping call is the writer: where the timer was started does not
        matter.
        Raises NotFoundError if no active timer. Permissions may have changed
        since the timer started, so they are checked again before anything is
        written: when the user may no longer log time on the timer's project
        or issue, the timer is discarded (and that is committed) and the
        refusal is raised, so a timer that cannot be logged never lingers.
        """
        timer = await self.get_current_timer(session, user)
        if timer is None:
            raise NotFoundError("No active timer")

        # Validate activity
        activity = await session.get(TimeEntryActivity, activity_id)
        if activity is None or not activity.active:
            raise ValidationError(
                message=f"Activity {activity_id} not found or inactive",
                field="activity_id",
            )

        try:
            await self._require_timer_allowed(session, user, timer, request=request)
        except AppError as exc:
            await session.delete(timer)
            await session.commit()
            exc.message = f"{exc.message}. The timer was discarded without logging time."
            raise

        return await self._stop_timer_internal(
            session, user, timer, activity_id=activity_id, comments=comments, origin=origin
        )

    async def discard_timer(self, session: AsyncSession, user: User) -> ActiveTimer:
        """Delete *user*'s running timer without logging time, and return it.

        Raises NotFoundError if no active timer (one outside the authenticating
        API key's project limit included). Needs no permission: discarding
        writes nothing, and a user may always drop their own timer.
        """
        timer = await self.get_current_timer(session, user)
        if timer is None:
            raise NotFoundError("No active timer")
        await session.delete(timer)
        await session.flush()
        return timer

    async def _require_timer_allowed(
        self, session: AsyncSession, user: User, timer: ActiveTimer, *, request: Request | None = None
    ) -> None:
        """Raise unless *user* may still log time where *timer* runs."""
        project = await session.get(Project, timer.project_id)
        if project is None:
            raise NotFoundError(f"Project {timer.project_id} not found")
        await self.require_can_log(session, user, project, timer.issue_id, request=request)

    async def _timer_still_allowed(self, session: AsyncSession, user: User, timer: ActiveTimer) -> bool:
        try:
            await self._require_timer_allowed(session, user, timer)
        except AppError:
            return False
        return True

    async def default_activity(self, session: AsyncSession) -> TimeEntryActivity | None:
        """The active activity marked default, else the first active one by position; None when none is active."""
        stmt = select(TimeEntryActivity).where(
            TimeEntryActivity.is_default.is_(True),
            TimeEntryActivity.active.is_(True),
        )
        activity = (await session.execute(stmt)).scalars().first()
        if activity is not None:
            return activity
        stmt = (
            select(TimeEntryActivity)
            .where(TimeEntryActivity.active.is_(True))
            .order_by(TimeEntryActivity.position, TimeEntryActivity.id)
            .limit(1)
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _stop_timer_internal(
        self,
        session: AsyncSession,
        user: User,
        timer: ActiveTimer,
        activity_id: int | None = None,
        comments: str | None = None,
        *,
        origin: TimeEntryOrigin = MANUAL_ORIGIN,
    ) -> TimeEntry:
        """Internal: stop a timer, create time entry, delete timer."""
        now = utcnow()
        hours = _compute_elapsed_hours(timer.started_at, now)

        # If no activity_id provided (auto-stop), use default activity
        if activity_id is None:
            default_activity = await self.default_activity(session)
            if default_activity is None:
                raise ValidationError(
                    message="No active activities available",
                    field="activity_id",
                )
            activity_id = default_activity.id

        comments = comments or timer.comments
        if hours == _get_max_timer_hours():
            cap_note = " [auto-capped at 12h]"
            comments = f"{comments}{cap_note}" if comments else cap_note.strip()

        entry = TimeEntry(
            project_id=timer.project_id,
            issue_id=timer.issue_id,
            user_id=user.id,
            activity_id=activity_id,
            hours=hours,
            comments=comments,
            spent_on=now.date(),
            is_billable=False,
            source=origin.source,
            api_key_id=origin.api_key_id,
            agent_session_id=origin.agent_session_id,
        )
        session.add(entry)

        # Delete the timer
        await session.delete(timer)
        await session.flush()
        await session.refresh(entry)
        return entry
