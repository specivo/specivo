"""The data behind the home dashboard: attention counts, active agent sessions, AI spend, hours, grouped activity.

Every block reads only what its viewer may see, through the same rules the
full pages apply:

- issues: ``IssueService.visible_issues_clause`` within the projects
  ``ProjectService.accessible_projects_clause`` admits;
- agent sessions: the viewer's own (sessions of their account's API keys)
  and those of service accounts that are members of a project the viewer can
  reach, a session tied to an issue only when the viewer can see that issue
  (as on a project's sessions page); the issue of the viewer's own session is
  shown only when visible; administrators see every session;
- issues assigned to agents: open, visible issues assigned to a service
  account;
- AI spend and hours: administrators (the instance report of
  :class:`AiSpendReportService`) and managers of AI spend (the report of
  the projects where their role reads everyone's AI usage); hours of the same
  projects through ``TimeEntryService.visible_entries_clause_any``;
- activity: :mod:`specivo.services.dashboard_activity`.

Every query is bounded (``LIMIT`` or an aggregate), and lookups are batched,
so the page costs the same number of queries whatever the data volume.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, true
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from specivo.core.config import get_settings
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import ROLE_WORKED, AgentWorkSession, AgentWorkSessionIssue
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.time_entry import ActiveTimer, TimeEntry
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.services.agent_session_service import CLIENT_KIND_AGENT
from specivo.services.ai_spend_report_service import AiSpendReportService, SpendReport
from specivo.services.api_key_scope import is_global_admin
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, entry_visibility_projects, projects_granting
from specivo.services.project_service import ProjectService
from specivo.services.time_entry_service import TimeEntryService, split_hours_columns

#: Spend periods of the dashboard switch: today, the last seven days, the running month (UTC days).
SPEND_PERIODS: tuple[str, ...] = ("today", "7d", "month")

#: Active sessions listed at most (the total is counted apart).
SESSIONS_LIMIT = 6
#: Rows of the "Assigned to agents" list.
AGENT_ISSUES_LIMIT = 6
#: Rows per spend breakdown.
BREAKDOWN_LIMIT = 5

_CLOSED = ("closed",)
_FINISHED = ("done", "closed")


def _visible(clause: ColumnElement[bool] | None) -> ColumnElement[bool]:
    """*clause*, or an always-true predicate when there is none (administrators)."""
    return true() if clause is None else clause


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@dataclass
class DashboardScope:
    """What the viewer may reach, computed once per request and shared by the blocks."""

    user: User
    projects: list[Project]
    project_ids: set[int]
    wiki_project_ids: set[int]
    issue_visibility: ColumnElement[bool] | None

    @property
    def is_admin(self) -> bool:
        return is_global_admin(self.user)

    def issue_visible(self) -> ColumnElement[bool]:
        """A predicate on ``Issue``: the viewer may see the issue (a reachable project and the visibility rule)."""
        return and_(id_in(Issue.project_id, self.project_ids), _visible(self.issue_visibility))

    def visible_issue_ids(self) -> Any:
        """A subquery of the ids of the issues the viewer may see."""
        return select(Issue.id).where(self.issue_visible())


async def load_scope(session: AsyncSession, user: User) -> DashboardScope:
    """The projects *user* may reach (by name), those whose wiki they may read, and the issue visibility clause.

    A project whose wiki module is off counts as one whose wiki nobody may read, admins included.
    """
    stmt = select(Project).order_by(Project.name)
    accessible = await ProjectService().accessible_projects_clause(session, user)
    if accessible is not None:
        stmt = stmt.where(accessible)
    projects = list((await session.execute(stmt)).scalars().all())
    wiki_ids = set()
    if projects:
        wiki_ids = await projects_granting(session, user, projects, Permission.VIEW_WIKI, module=True)
    return DashboardScope(
        user=user,
        projects=projects,
        project_ids={p.id for p in projects},
        wiki_project_ids=wiki_ids,
        issue_visibility=await IssueService().visible_issues_clause(session, user),
    )


# ---------------------------------------------------------------------------
# Needs attention
# ---------------------------------------------------------------------------


@dataclass
class AttentionCounts:
    open_issues: int = 0
    feedback: int = 0
    blocked: int = 0
    overdue: int = 0


def _blocked_clause(scope: DashboardScope) -> ColumnElement[bool]:
    """Issues another visible, unfinished issue blocks (an open ``blocks`` relation)."""
    blocker = aliased(Issue)
    blocker_status = aliased(IssueStatus)
    return exists().where(
        IssueRelation.issue_to_id == Issue.id,
        IssueRelation.relation_type == "blocks",
        blocker.id == IssueRelation.issue_from_id,
        blocker_status.id == blocker.status_id,
        blocker_status.category.not_in(_FINISHED),
        blocker.id.in_(scope.visible_issue_ids()),
    )


async def attention_counts(session: AsyncSession, scope: DashboardScope, today: date) -> AttentionCounts:
    """Counts over the viewer's assigned issues, in one query.

    - open: not in a ``closed`` status (the "My open issues" table);
    - feedback: in a status named Feedback;
    - overdue: unfinished (not ``done`` or ``closed``) and due before *today*;
    - blocked: unfinished and blocked by an unfinished issue the viewer can see.
    """
    if not scope.project_ids:
        return AttentionCounts()
    unfinished = IssueStatus.category.not_in(_FINISHED)
    row = (
        await session.execute(
            select(
                func.count().filter(IssueStatus.category.not_in(_CLOSED)),
                func.count().filter(func.lower(IssueStatus.name) == "feedback"),
                func.count().filter(unfinished, _blocked_clause(scope)),
                func.count().filter(unfinished, Issue.due_date.is_not(None), Issue.due_date < today),
            )
            .select_from(Issue)
            .join(IssueStatus, Issue.status_id == IssueStatus.id)
            .where(
                Issue.assigned_to_id == scope.user.id,
                id_in(Issue.project_id, scope.project_ids),
                _visible(scope.issue_visibility),
            )
        )
    ).one()
    return AttentionCounts(open_issues=row[0], feedback=row[1], blocked=row[2], overdue=row[3])


async def my_open_issues(
    session: AsyncSession, scope: DashboardScope, *, offset: int, limit: int
) -> tuple[list[Issue], int]:
    """A page of the viewer's open assigned issues, most recently updated first, and their total."""
    if not scope.project_ids:
        return [], 0
    where = (
        Issue.assigned_to_id == scope.user.id,
        IssueStatus.category.not_in(_CLOSED),
        id_in(Issue.project_id, scope.project_ids),
        _visible(scope.issue_visibility),
    )
    total = (
        await session.execute(
            select(func.count()).select_from(Issue).join(IssueStatus, Issue.status_id == IssueStatus.id).where(*where)
        )
    ).scalar_one()
    issues = list(
        (
            await session.execute(
                select(Issue)
                .join(IssueStatus, Issue.status_id == IssueStatus.id)
                .where(*where)
                .options(selectinload(Issue.tracker), selectinload(Issue.status), selectinload(Issue.priority))
                .order_by(Issue.updated_at.desc(), Issue.id.desc())
                .offset(offset)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return issues, int(total)


async def issue_flags(
    session: AsyncSession, scope: DashboardScope, issues: list[Issue], today: date
) -> dict[int, dict[str, bool]]:
    """Per issue of *issues*: ``overdue``, ``blocked`` and ``agent`` (an active agent session works on it)."""
    if not issues:
        return {}
    ids = [i.id for i in issues]
    blocked = set(
        (await session.execute(select(Issue.id).where(Issue.id.in_(ids), _blocked_clause(scope)))).scalars().all()
    )
    cutoff = utcnow() - timedelta(seconds=get_settings().agent_session_timeout)
    agent = set(
        (
            await session.execute(
                select(AgentSession.issue_id)
                .where(
                    AgentSession.issue_id.in_(ids),
                    AgentSession.client_kind == CLIENT_KIND_AGENT,
                    AgentSession.ended_at.is_(None),
                    AgentSession.last_activity_at >= cutoff,
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    flags: dict[int, dict[str, bool]] = {}
    for issue in issues:
        finished = issue.status is not None and issue.status.category in _FINISHED
        flags[issue.id] = {
            "overdue": not finished and issue.due_date is not None and issue.due_date < today,
            "blocked": not finished and issue.id in blocked,
            "agent": issue.id in agent,
        }
    return flags


# ---------------------------------------------------------------------------
# Agents working now
# ---------------------------------------------------------------------------


@dataclass
class ActiveSessionView:
    id: int
    user_id: int
    account: str
    is_service_account: bool
    client_name: str | None
    client_version: str | None
    #: First and last work the viewer may see (the visible links of the tree); ``None`` without any.
    started_at: datetime | None
    last_activity_at: datetime | None
    issue_key: str | None = None
    issue_subject: str | None = None
    status_name: str | None = None
    timer_started_at: datetime | None = None
    #: Visible subagents (rows below the parent) of the session.
    subagents: int = 0

    @property
    def timer_elapsed(self) -> str | None:
        """The running timer on the session's issue as ``H:MM``, or None."""
        if self.timer_started_at is None:
            return None
        minutes = max(0, int((utcnow() - self.timer_started_at).total_seconds() // 60))
        return f"{minutes // 60}:{minutes % 60:02d}"


def _agent_accounts(scope: DashboardScope) -> Any:
    """A subquery of the service accounts that are members (directly or through a group) of a project in *scope*."""
    groups = select(UserGroupMember.group_id).where(UserGroupMember.user_id == User.id)
    member = (
        select(Member.id)
        .where(
            id_in(Member.project_id, scope.project_ids),
            or_(Member.user_id == User.id, Member.group_id.in_(groups)),
        )
        .exists()
    )
    return select(User.id).where(User.is_service_account.is_(True), member)


def _link_visible(scope: DashboardScope, link: Any = AgentWorkSessionIssue) -> ColumnElement[bool]:
    """A link of the read model the viewer may see: in a project they reach, to an issue they may see (or none).

    *link* is ``AgentWorkSessionIssue`` or an alias of it.
    """
    if scope.is_admin:
        return true()
    return and_(
        id_in(link.project_id, scope.project_ids),
        or_(link.issue_id.is_(None), link.issue_id.in_(scope.visible_issue_ids())),
    )


def _active_view(
    scope: DashboardScope,
    row: AgentWorkSession,
    login: str,
    display_name: str | None,
    is_sa: bool,
    children: int | None,
    has_own_link: bool,
    first_seen: datetime | None,
    last_seen: datetime | None,
) -> ActiveSessionView:
    """One active session as the dashboard shows it, under the session page's rules.

    A root the viewer sees only for its visible members (a stub: no visible
    link of its own) shows nothing of its own: no client, version or tool
    (``agent_work_session_reads.own_fields``). The times shown are the first
    and last evidence of the tree's visible links, never the row's own
    columns, which include hidden work; an administrator falls back to the
    row's times when the tree has no link.
    """
    from specivo.services.agent_work_session_reads import own_fields

    # As on the session page, owning the session is no exemption: only an administrator sees every link.
    sees_all = scope.is_admin
    own = own_fields(row, stub=not (has_own_link or sees_all))
    started, last = first_seen, last_seen
    if sees_all and (started is None or last is None):
        started, last = row.started_at, row.tree_last_activity_at
    return ActiveSessionView(
        id=row.id,
        user_id=row.user_id,
        account=login if is_sa else (display_name or login),
        is_service_account=bool(is_sa),
        client_name=own.client_name or own.tool_slug,
        client_version=own.client_version if own.client_name else None,
        started_at=started,
        last_activity_at=last,
        subagents=int(children or 0),
    )


def _trees_visible(scope: DashboardScope, root: Any) -> list[ColumnElement[bool]]:
    """The session trees the viewer may see on the dashboard.

    Administrators see every tree. Everyone else sees their own account's
    trees, and the trees of the agents (service accounts) of the projects
    they can reach that have a link to an issue they may see (or a
    project-level link) there, so nothing about hidden issues or other
    projects shows. A tree linked to nothing is listed nowhere.
    """
    if scope.is_admin:
        return []
    if not scope.project_ids:
        return [root.user_id == scope.user.id]
    linked = exists().where(AgentWorkSessionIssue.root_id == root.id, _link_visible(scope))
    return [or_(root.user_id == scope.user.id, and_(root.user_id.in_(_agent_accounts(scope)), linked))]


async def active_sessions(
    session: AsyncSession, scope: DashboardScope, *, limit: int = SESSIONS_LIMIT
) -> tuple[list[ActiveSessionView], int]:
    """The agent sessions active now that the viewer may see (parents, with their subagents), and their count.

    A parent of the agent sessions read model is active when it has not
    ended and a member of its tree was active within the session timeout.
    API client windows are never in the read model. Newest activity first.
    A session's issue is the most recently worked issue of its tree the
    viewer may see; its running timer is its account's timer on that issue.
    """
    cutoff = utcnow() - timedelta(seconds=get_settings().agent_session_timeout)
    root = AgentWorkSession
    conditions = [
        root.id == root.root_id,
        root.ended_at.is_(None),
        root.tree_last_activity_at >= cutoff,
        *_trees_visible(scope, root),
    ]
    total = (await session.execute(select(func.count()).select_from(root).where(*conditions))).scalar_one()
    if not total:
        return [], 0
    member = aliased(AgentWorkSession, name="dash_member")
    visible_children = (
        select(func.count())
        .select_from(member)
        .where(
            member.root_id == root.id,
            member.id != root.id,
            exists().where(AgentWorkSessionIssue.work_session_id == member.id, _link_visible(scope)),
        )
        .scalar_subquery()
    )
    tree_links = aliased(AgentWorkSessionIssue, name="dash_tree_link")
    tree_visible = [tree_links.root_id == root.id, _link_visible(scope, tree_links)]
    first_seen = select(func.min(tree_links.first_at)).where(*tree_visible).scalar_subquery()
    last_seen = select(func.max(tree_links.last_at)).where(*tree_visible).scalar_subquery()
    own_link = exists().where(AgentWorkSessionIssue.work_session_id == root.id, _link_visible(scope)).label("own_link")
    rows = (
        await session.execute(
            select(
                root,
                User.login,
                User.display_name,
                User.is_service_account,
                visible_children,
                own_link,
                first_seen,
                last_seen,
            )
            .join(User, User.id == root.user_id)
            .where(*conditions)
            .order_by(root.tree_last_activity_at.desc(), root.id.desc())
            .limit(limit)
        )
    ).all()
    views = [
        _active_view(scope, s, login, display_name, is_sa, children, has_own, first, last)
        for s, login, display_name, is_sa, children, has_own, first, last in rows
    ]
    issue_rows = (
        await session.execute(
            select(
                AgentWorkSessionIssue.root_id,
                Issue.id,
                Issue.project_key,
                Issue.sequence_number,
                Issue.subject,
                IssueStatus.name,
            )
            .join(Issue, Issue.id == AgentWorkSessionIssue.issue_id)
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(
                AgentWorkSessionIssue.root_id.in_([v.id for v in views]),
                AgentWorkSessionIssue.role == ROLE_WORKED,
                # An issue the viewer can no longer see is left off their session.
                Issue.id.in_(scope.visible_issue_ids()),
            )
            .order_by(AgentWorkSessionIssue.root_id, AgentWorkSessionIssue.last_at.desc(), Issue.id.desc())
            .ext(distinct_on(AgentWorkSessionIssue.root_id))
        )
    ).all()
    issues = {r[0]: r for r in issue_rows}
    if not issues:
        return views, int(total)
    timers = {
        (t.user_id, t.issue_id): t.started_at
        for t in (
            await session.execute(
                select(ActiveTimer).where(
                    ActiveTimer.user_id.in_({v.user_id for v in views}),
                    ActiveTimer.issue_id.in_({r[1] for r in issue_rows}),
                )
            )
        ).scalars()
    }
    for view in views:
        row = issues.get(view.id)
        if row is None:
            continue
        view.issue_key = f"{row[2]}-{row[3]}"
        view.issue_subject = row[4]
        view.status_name = row[5]
        view.timer_started_at = timers.get((view.user_id, row[1]))
    return views, int(total)


@dataclass
class AgentIssueView:
    """An open issue assigned to an agent (service account), for the dashboard."""

    issue_key: str
    subject: str
    status_name: str
    account: str
    updated_at: datetime


async def agent_issues(
    session: AsyncSession, scope: DashboardScope, *, limit: int = AGENT_ISSUES_LIMIT
) -> tuple[list[AgentIssueView], int]:
    """The open issues the viewer can see that are assigned to a service account, and their count.

    Most recently updated first: the update time is the issue's last activity.
    """
    if not scope.project_ids:
        return [], 0
    where = (
        User.is_service_account.is_(True),
        IssueStatus.category.not_in(_CLOSED),
        id_in(Issue.project_id, scope.project_ids),
        _visible(scope.issue_visibility),
    )
    base = (
        select(Issue.project_key, Issue.sequence_number, Issue.subject, IssueStatus.name, User.login, Issue.updated_at)
        .join(IssueStatus, Issue.status_id == IssueStatus.id)
        .join(User, User.id == Issue.assigned_to_id)
        .where(*where)
    )
    total = (await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    if not total:
        return [], 0
    rows = (await session.execute(base.order_by(Issue.updated_at.desc(), Issue.id.desc()).limit(limit))).all()
    views = [
        AgentIssueView(issue_key=f"{key}-{seq}", subject=subject, status_name=status, account=login, updated_at=updated)
        for key, seq, subject, status, login, updated in rows
    ]
    return views, int(total)


# ---------------------------------------------------------------------------
# AI spend and hours
# ---------------------------------------------------------------------------


async def spend_projects(session: AsyncSession, scope: DashboardScope) -> list[Project] | None:
    """The projects whose AI spend the viewer manages, or None for an administrator (the whole instance).

    A manager of AI spend in a project holds a role granting ``view_ai_usage``
    with the AI usage visibility "all" there: they read everyone's entries,
    as in the project's spend report. Empty: the viewer gets no spend block.
    """
    if scope.is_admin:
        return None
    managed = await entry_visibility_projects(session, scope.user, Permission.VIEW_AI_USAGE, "ai_usage_visibility")
    ids = set(managed.everything) & scope.project_ids
    return [p for p in scope.projects if p.id in ids]


def period_range(period: str, today: date) -> tuple[date, date]:
    """The UTC days of a :data:`SPEND_PERIODS` value (unknown values read as ``month``)."""
    if period == "today":
        return today, today
    if period == "7d":
        return today - timedelta(days=6), today
    return today.replace(day=1), today


@dataclass
class SpendSummary:
    """The dashboard's spend block: two reports over the same entries, and the hours logged."""

    period: str
    date_from: date
    date_to: date
    by_project: SpendReport
    by_model: SpendReport
    #: Measured agent time (summed) plus the agent-logged estimates that count (see :func:`agent_hours`).
    agent_hours: Decimal = Decimal(0)
    people_hours: Decimal = Decimal(0)
    #: Whether some of ``agent_hours`` is measured, and whether some is estimated (hand-logged by agents).
    agent_measured: bool = False
    agent_estimated: bool = False

    @property
    def agent_basis(self) -> str:
        """``measured``, ``partly_estimated``, ``estimated``, or ``""`` when there are no agent hours."""
        if self.agent_measured:
            return "partly_estimated" if self.agent_estimated else "measured"
        return "estimated" if self.agent_estimated else ""

    @property
    def totals(self) -> Any:
        return self.by_project.totals


async def spend_summary(
    session: AsyncSession, scope: DashboardScope, period: str, today: date, projects: list[Project] | None
) -> SpendSummary:
    """AI spend of *period* grouped by project and by model, from :class:`AiSpendReportService`.

    *projects* is :func:`spend_projects`: None reads the instance report
    (administrators), a list the report of that set of projects (managers).
    Hours cover the same projects. Sorted by name, as the reports are by
    default.
    """
    first, last = period_range(period, today)
    reports = AiSpendReportService()
    common: dict[str, Any] = {
        "project": None,
        "projects": projects,
        "date_from": first,
        "date_to": last,
        "with_agent_time": False,
    }
    by_project = await reports.report(session, scope.user, group_by=("project",), **common)
    by_model = await reports.report(session, scope.user, group_by=("model",), **common)
    hours_ids = scope.project_ids if projects is None else {p.id for p in projects}
    _logged, people_hours = await logged_hours(session, scope, first, last, hours_ids)
    agent = await agent_hours(session, scope, first, last, projects, hours_ids)
    return SpendSummary(
        period=period,
        date_from=first,
        date_to=last,
        by_project=by_project,
        by_model=by_model,
        agent_hours=agent.hours,
        people_hours=people_hours,
        agent_measured=agent.measured,
        agent_estimated=agent.estimated,
    )


@dataclass(frozen=True, slots=True)
class AgentHours:
    """The dashboard's agent hours: measured agent time plus the estimates that count."""

    hours: Decimal = Decimal(0)
    measured: bool = False
    estimated: bool = False


async def agent_hours(
    session: AsyncSession,
    scope: DashboardScope,
    first: date,
    last: date,
    projects: list[Project] | None,
    project_ids: set[int],
) -> AgentHours:
    """Agent hours from *first* to *last*: measured agent time, plus agent-logged time where nothing is measured.

    Measured: the summed active time (``AgentTimeService``) of the AI usage
    entries the spend block reports (*projects*, None for the instance, with
    the report's visibility). Estimates: agent-logged time entries
    (``agent_logged_clause``) in *project_ids* the viewer may read, counted
    only on issues without measured time in the range, and those without an
    issue only when their project has none in the range. Never both for one
    issue, so nothing is counted twice.
    """
    from specivo.services.agent_time_service import AgentTimeService

    times = AgentTimeService()
    usage = await AiSpendReportService().report_conditions(
        session, scope.user, project=None, projects=projects, date_from=first, date_to=last
    )
    measured = await times.totals(session, usage, wall=False)
    counted = Decimal(0)
    if project_ids:
        entries: list[Any] = [TimeEntry.spent_on.between(first, last), id_in(TimeEntry.project_id, project_ids)]
        visible = await TimeEntryService().visible_entries_clause_any(session, scope.user)
        if visible is not None:
            entries.append(visible)
        _estimate, counted = await times.estimate_where_unmeasured(session, entries, usage)
    hours = (Decimal(measured.active_seconds) / 3600 + counted).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return AgentHours(hours=hours, measured=measured.measured, estimated=counted > 0)


async def logged_hours(
    session: AsyncSession, scope: DashboardScope, first: date, last: date, project_ids: set[int]
) -> tuple[Decimal, Decimal]:
    """Hours logged in *project_ids* from *first* to *last* the viewer may see: ``(agents, people)``.

    Agents' hours are the agent-logged entries (``agent_logged_clause``: over
    MCP or REST with an API key, or by a service account); people's hours are
    the rest, so time an agent logged under a person's account no longer
    counts as the person's.
    """
    if not project_ids:
        return Decimal(0), Decimal(0)
    people, agents = split_hours_columns()
    stmt = select(agents, people).where(
        TimeEntry.spent_on.between(first, last), id_in(TimeEntry.project_id, project_ids)
    )
    visible = await TimeEntryService().visible_entries_clause_any(session, scope.user)
    if visible is not None:
        stmt = stmt.where(visible)
    agent_hours, people_hours = (await session.execute(stmt)).one()
    return Decimal(agent_hours), Decimal(people_hours)


__all__ = [
    "SPEND_PERIODS",
    "ActiveSessionView",
    "AgentIssueView",
    "AttentionCounts",
    "DashboardScope",
    "SpendSummary",
    "active_sessions",
    "agent_issues",
    "attention_counts",
    "issue_flags",
    "load_scope",
    "agent_hours",
    "logged_hours",
    "my_open_issues",
    "period_range",
    "spend_projects",
    "spend_summary",
]
