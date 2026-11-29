"""Reads of the agent sessions read model: a project's session list, one session, and who may see them.

The listed unit is an ``agent_work_sessions`` row: the main thread of a client
session (a parent), one of its subagent threads (a child), or a connection
window whose client session is unknown ("connection only"). Rows of one tree
share ``root_id``; the list pages over roots and shows the other rows of the
tree under them.

Visibility comes from the issue links (``agent_work_session_issues``): a row
is visible in a project to a reader when it has a link in the project to an
issue the reader may see, or a project-level link (``issue_id`` ``NULL``). A
tree is the project's when any member is visible. Links, step counts, times
and activity of issues the reader cannot see are left out everywhere, so a
tree that also worked on hidden issues is shown without that part and with
nothing that says it exists. A session with no link in any project is listed
nowhere (decision 13 of the design).

Measured time, usage and work activity follow the AI usage rules on top
(``AiUsageService.visible_entries_clause`` and the activity rule through the
anchor entries), and never count an entry of an issue the reader cannot see.

Every read is a fixed number of queries for a page, whatever the number of
rows, children or issues.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    case,
    distinct,
    exists,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.exceptions import NotFoundError
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import (
    IDENTITY_CONNECTION,
    IDENTITY_REPORTER,
    ROLE_WORKED,
    THREAD_SUBAGENT,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.agent_work_summary import Segment, _segments

if TYPE_CHECKING:
    from specivo.services.agent_time_service import AgentTotals

#: Children of one parent loaded with a page of the list; the session page has them all.
CHILDREN_PER_PARENT = 50
#: Children (direct ones) a session page lists.
CHILDREN_ON_PAGE = 500
#: Work activity rows read for one page of the list or one session page (newest days first).
MAX_ACTIVITY_ROWS = 2000

STATE_RUNNING = "running"
STATE_COMPLETED = "completed"
STATE_IDLE = "idle"

#: A client session as usage entries and activity rows name it: ``(user id, client session id)``.
ClientKey = tuple[int, str]


def _timeout_seconds() -> int:
    from specivo.services.agent_session_service import _get_session_timeout

    return _get_session_timeout()


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


async def visible_issue_ids(session: AsyncSession, viewer: User, project: Project) -> Select[Any] | None:
    """The ids of *project*'s issues *viewer* may see, or ``None`` for every issue (an administrator)."""
    from specivo.services.issue_service import IssueService

    clause = await IssueService().project_visible_issues_clause(session, viewer, project)
    if clause is None:
        return None
    return select(Issue.id).where(Issue.project_id == project.id, clause)


async def visible_link_clause(session: AsyncSession, viewer: User, project: Project) -> ColumnElement[bool]:
    """The predicate on ``agent_work_session_issues`` keeping the links of *project* that *viewer* may see.

    A link to an issue the reader may see, or a project-level link. Nothing
    for a project outside the authenticating API key's project limit.
    """
    from specivo.services.api_key_scope import project_in_scope

    if not project_in_scope(project.id):
        return false()
    in_project = AgentWorkSessionIssue.project_id == project.id
    issues = await visible_issue_ids(session, viewer, project)
    if issues is None:
        return in_project
    return and_(in_project, or_(AgentWorkSessionIssue.issue_id.is_(None), AgentWorkSessionIssue.issue_id.in_(issues)))


def _row_visible(row: Any, link_visible: ColumnElement[bool]) -> ColumnElement[bool]:
    """*row* (an ``AgentWorkSession`` entity or alias) has a visible link of its own."""
    return exists().where(AgentWorkSessionIssue.work_session_id == row.id, link_visible)


def _tree_visible(root: Any, link_visible: ColumnElement[bool]) -> ColumnElement[bool]:
    """The tree of *root* has a member with a visible link (``ix_awsi_project_root``)."""
    return exists().where(AgentWorkSessionIssue.root_id == root.id, link_visible)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkSessionFilters:
    """Narrows a project's session list; ``None`` leaves a field out.

    *issue_id*: trees with a member linked to the issue with role ``worked``.
    *active* ``True`` keeps the trees with a member active within the session
    timeout that has not ended, ``False`` the others. *external_session_id*:
    trees with a member of that client session.
    """

    user_id: int | None = None
    issue_id: int | None = None
    active: bool | None = None
    external_session_id: str | None = None


@dataclass
class LinkView:
    """One visible link of one row, with its issue's key and subject (empty for a project-level link)."""

    work_session_id: int
    issue_id: int | None
    issue_key: str
    subject: str
    role: str
    step_count: int
    first_at: datetime
    last_at: datetime


@dataclass
class ThreadWork:
    """What one thread (or a whole client session) did on the agent's machine, from visible activity rows."""

    runs: int = 0
    files_changed: int = 0
    test_runs: int = 0
    test_runs_failed: int = 0
    rows: int = 0
    #: Length of the union of the thread's timeline spans, in seconds: its time "about".
    span_seconds: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None


@dataclass
class Member:
    """One row of a tree as a reader sees it: the row, its visible links, its state."""

    row: AgentWorkSession
    links: list[LinkView] = field(default_factory=list)
    #: The row has a link to the issue of the list's issue filter (role worked).
    matched: bool = False

    @property
    def id(self) -> int:
        return self.row.id

    @property
    def is_subagent(self) -> bool:
        return self.row.thread_kind == THREAD_SUBAGENT

    @property
    def step_count(self) -> int:
        """Specivo steps counted over the visible links only."""
        return sum(link.step_count for link in self.links)

    @property
    def started_at(self) -> datetime:
        """The first visible link's first evidence; the row's own start without links."""
        return min((link.first_at for link in self.links), default=self.row.started_at)

    @property
    def last_activity_at(self) -> datetime:
        return max((link.last_at for link in self.links), default=self.row.last_activity_at)

    def state(self, now: datetime | None = None) -> str:
        """``running`` (active within the session timeout, not ended), ``completed`` (ended) or ``idle``."""
        if self.row.ended_at is not None:
            return STATE_COMPLETED
        last = self.row.last_activity_at
        if ((now or utcnow()) - last).total_seconds() < _timeout_seconds():
            return STATE_RUNNING
        return STATE_IDLE

    def issue_links(self) -> list[LinkView]:
        """The visible links to issues (project-level ones left out), worked before touched, newest first."""
        links = [link for link in self.links if link.issue_id is not None]
        return sorted(links, key=lambda link: (link.role != ROLE_WORKED, -link.last_at.timestamp(), link.issue_key))


@dataclass
class Account:
    login: str
    display_name: str
    is_service_account: bool


@dataclass
class Tree:
    """A root of the list with what the reader may see of its tree."""

    root: Member
    account: Account
    #: The root's own links are all hidden: shown as a stub so its visible children have a place.
    stub: bool
    children: list[Member]
    #: Visible children in the tree, also those beyond the loaded ones.
    child_total: int
    #: How the root's connections were matched (``declared``, ``marks``, ``origin``); empty without one.
    matches: tuple[str, ...]
    #: Calls over the root's connections, as counted live.
    tool_calls: int
    client_type: str | None

    @property
    def members(self) -> list[Member]:
        return [self.root, *self.children]

    def issue_links(self) -> list[LinkView]:
        """The tree's visible issue links, one per issue (the root's first, then the newest)."""
        seen: dict[int, LinkView] = {}
        for member in self.members:
            for link in member.issue_links():
                if link.issue_id is not None and link.issue_id not in seen:
                    seen[link.issue_id] = link
        return list(seen.values())

    @property
    def step_count(self) -> int:
        return sum(member.step_count for member in self.members)

    def state(self, now: datetime | None = None) -> str:
        """The tree's state: running when any member is."""
        now = now or utcnow()
        if self.root.row.ended_at is None and (now - self.root.row.tree_last_activity_at).total_seconds() < (
            _timeout_seconds()
        ):
            return STATE_RUNNING
        return self.root.state(now)

    @property
    def last_activity_at(self) -> datetime:
        return max(member.last_activity_at for member in self.members)

    @property
    def started_at(self) -> datetime:
        return min(member.started_at for member in self.members)


@dataclass
class TreePage:
    trees: list[Tree]
    #: Roots matching the filters.
    total: int
    #: Visible non-root members of the matching trees.
    subagent_total: int
    #: Some visible session in the project has reporter data (else the list shows the reporter hint).
    has_reporter: bool


@dataclass
class ConnectionView:
    """One connection window a session ran over."""

    id: int
    client_type: str | None
    client_name: str | None
    client_version: str | None
    match: str
    evidence: int
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    tool_call_count: int


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


async def filters_for(
    session: AsyncSession,
    project: Project,
    viewer: User,
    *,
    account: str | None = None,
    issue_ref: str | None = None,
    active: bool | None = None,
    external_session_id: str | None = None,
) -> WorkSessionFilters | None:
    """Resolve a list request's filters, or ``None`` when nothing can match.

    An unknown login, an issue outside the project and one the reader cannot
    see all give ``None``, so the list is empty and tells nothing about the issue.
    """
    from specivo.services.agent_session_service import AgentSessionService

    resolved = await AgentSessionService().filters_for(
        session,
        project.id,
        viewer,
        account=account,
        issue_ref=issue_ref,
        active=active,
        external_session_id=external_session_id,
    )
    if resolved is None:
        return None
    return WorkSessionFilters(
        user_id=resolved.user_id,
        issue_id=resolved.issue_id,
        active=resolved.active,
        external_session_id=resolved.external_session_id,
    )


def _filter_conditions(filters: WorkSessionFilters, root: Any) -> list[ColumnElement[bool]]:
    member = aliased(AgentWorkSession, name="filter_member")
    out: list[ColumnElement[bool]] = []
    if filters.user_id is not None:
        out.append(root.user_id == filters.user_id)
    if filters.issue_id is not None:
        out.append(
            exists().where(
                AgentWorkSessionIssue.root_id == root.id,
                AgentWorkSessionIssue.issue_id == filters.issue_id,
                AgentWorkSessionIssue.role == ROLE_WORKED,
            )
        )
    if filters.external_session_id is not None:
        out.append(exists().where(member.root_id == root.id, member.external_session_id == filters.external_session_id))
    if filters.active is not None:
        since = utcnow() - timedelta(seconds=_timeout_seconds())
        open_now = and_(root.ended_at.is_(None), root.tree_last_activity_at >= since)
        out.append(open_now if filters.active else not_(open_now))
    return out


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _matches_column(row: Any) -> Any:
    return (
        select(func.array_agg(distinct(AgentWorkSessionConnection.match)))
        .where(AgentWorkSessionConnection.work_session_id == row.id)
        .scalar_subquery()
    )


def _calls_column(row: Any) -> Any:
    return (
        select(func.coalesce(func.sum(AgentSession.tool_call_count), 0))
        .join(AgentWorkSessionConnection, AgentWorkSessionConnection.agent_session_id == AgentSession.id)
        .where(AgentWorkSessionConnection.work_session_id == row.id)
        .scalar_subquery()
    )


def _client_type_column(row: Any) -> Any:
    return (
        select(AgentSession.client_type)
        .join(AgentWorkSessionConnection, AgentWorkSessionConnection.agent_session_id == AgentSession.id)
        .where(AgentWorkSessionConnection.work_session_id == row.id)
        .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
        .limit(1)
        .scalar_subquery()
    )


async def list_for_project(
    session: AsyncSession,
    project: Project,
    viewer: User,
    filters: WorkSessionFilters | None = None,
    offset: int = 0,
    limit: int = 25,
) -> TreePage:
    """One page of *project*'s session trees that *viewer* may see, most recently active first.

    Four queries whatever the page holds: the counts, the roots (with their
    account, connection matches and calls), the children of those roots (at
    most :data:`CHILDREN_PER_PARENT` each, the issue filter's matches first,
    then the most recently active) and the visible links of every loaded row.
    """
    filters = filters or WorkSessionFilters()
    link_visible = await visible_link_clause(session, viewer, project)
    root = AgentWorkSession
    conditions = [root.id == root.root_id, _tree_visible(root, link_visible), *_filter_conditions(filters, root)]

    matching = select(root.id).where(*conditions).subquery("matching_roots")
    member = aliased(AgentWorkSession, name="counted_member")
    reporter = aliased(AgentWorkSession, name="reporter_member")
    counts = (
        await session.execute(
            select(
                select(func.count()).select_from(matching).scalar_subquery(),
                select(func.count())
                .select_from(member)
                .where(
                    member.root_id.in_(select(matching.c.id)),
                    member.id != member.root_id,
                    _row_visible(member, link_visible),
                )
                .scalar_subquery(),
                exists()
                .where(
                    AgentWorkSessionIssue.work_session_id == reporter.id,
                    reporter.identity == IDENTITY_REPORTER,
                    link_visible,
                )
                .label("has_reporter"),
            )
        )
    ).one()
    total, subagent_total, has_reporter = int(counts[0] or 0), int(counts[1] or 0), bool(counts[2])
    if not total:
        return TreePage([], 0, 0, has_reporter)

    rows = (
        await session.execute(
            select(
                root,
                User.login,
                User.display_name,
                User.is_service_account,
                _matches_column(root),
                _calls_column(root),
                _client_type_column(root),
            )
            .join(User, User.id == root.user_id)
            .where(*conditions)
            .order_by(root.tree_last_activity_at.desc(), root.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).all()
    if not rows:
        return TreePage([], total, subagent_total, has_reporter)
    root_ids = [r[0].id for r in rows]
    children, child_totals = await _children(session, root_ids, link_visible, filters.issue_id)
    links = await links_of(session, link_visible, [*root_ids, *(c.id for kids in children.values() for c in kids)])

    trees = []
    for row, login, display_name, is_sa, matches, calls, client_type in rows:
        root_member = _member(row, links, filters.issue_id)
        kids = [_member(child, links, filters.issue_id) for child in children.get(row.id, [])]
        trees.append(
            Tree(
                root=root_member,
                account=Account(login=login, display_name=display_name or login, is_service_account=bool(is_sa)),
                stub=not root_member.links,
                children=kids,
                child_total=child_totals.get(row.id, 0),
                matches=tuple(sorted(m for m in (matches or []) if m)),
                tool_calls=int(calls or 0),
                client_type=client_type,
            )
        )
    return TreePage(trees, total, subagent_total, has_reporter)


def _member(row: AgentWorkSession, links: dict[int, list[LinkView]], issue_id: int | None) -> Member:
    own = links.get(row.id, [])
    matched = issue_id is not None and any(link.issue_id == issue_id and link.role == ROLE_WORKED for link in own)
    return Member(row=row, links=own, matched=matched)


async def _children(
    session: AsyncSession, root_ids: Sequence[int], link_visible: ColumnElement[bool], issue_id: int | None
) -> tuple[dict[int, list[AgentWorkSession]], dict[int, int]]:
    """The visible non-root rows of the trees of *root_ids*, at most :data:`CHILDREN_PER_PARENT` per tree."""
    if not root_ids:
        return {}, {}
    child = AgentWorkSession
    order: list[Any] = []
    if issue_id is not None:
        matched = exists().where(
            AgentWorkSessionIssue.work_session_id == child.id,
            AgentWorkSessionIssue.issue_id == issue_id,
            AgentWorkSessionIssue.role == ROLE_WORKED,
        )
        order.append(case((matched, 0), else_=1))
    order += [child.last_activity_at.desc(), child.id.desc()]
    ranked = (
        select(
            child.id.label("child_id"),
            func.row_number().over(partition_by=child.root_id, order_by=order).label("rank"),
            func.count().over(partition_by=child.root_id).label("visible"),
        )
        .where(child.root_id.in_(list(root_ids)), child.id != child.root_id, _row_visible(child, link_visible))
        .subquery("ranked_children")
    )
    rows = (
        await session.execute(
            select(child, ranked.c.visible)
            .join(ranked, ranked.c.child_id == child.id)
            .where(ranked.c.rank <= CHILDREN_PER_PARENT)
            .order_by(child.root_id, ranked.c.rank)
        )
    ).all()
    out: dict[int, list[AgentWorkSession]] = defaultdict(list)
    totals: dict[int, int] = {}
    for row, visible in rows:
        out[row.root_id].append(row)
        totals[row.root_id] = int(visible)
    return out, totals


async def links_of(
    session: AsyncSession, link_visible: ColumnElement[bool], row_ids: Iterable[int]
) -> dict[int, list[LinkView]]:
    """The visible links of each row of *row_ids*, with their issue's key and subject (one query)."""
    ids = list(dict.fromkeys(row_ids))
    if not ids:
        return {}
    rows = (
        await session.execute(
            select(AgentWorkSessionIssue, Issue.project_key, Issue.sequence_number, Issue.subject)
            .outerjoin(Issue, Issue.id == AgentWorkSessionIssue.issue_id)
            .where(AgentWorkSessionIssue.work_session_id.in_(ids), link_visible)
        )
    ).all()
    out: dict[int, list[LinkView]] = defaultdict(list)
    for link, key, number, subject in rows:
        out[link.work_session_id].append(
            LinkView(
                work_session_id=link.work_session_id,
                issue_id=link.issue_id,
                issue_key=f"{key}-{number}" if link.issue_id is not None and key else "",
                subject=subject or "",
                role=link.role,
                step_count=link.step_count,
                first_at=link.first_at,
                last_at=link.last_at,
            )
        )
    return out


# ---------------------------------------------------------------------------
# One session
# ---------------------------------------------------------------------------


async def get_for_project(session: AsyncSession, project: Project, row_id: int, viewer: User) -> AgentWorkSession:
    """Row *row_id* if *viewer* may see it in *project*; ``NotFoundError`` otherwise.

    Visible: a visible link of its own, or (a parent shown as a stub) a
    direct child with one. A row of another project, one whose links are all
    hidden and one that does not exist look the same.
    """
    link_visible = await visible_link_clause(session, viewer, project)
    row = AgentWorkSession
    child = aliased(AgentWorkSession, name="visible_child")
    found = await session.scalar(
        select(row).where(
            row.id == row_id,
            or_(
                _row_visible(row, link_visible),
                exists().where(child.parent_id == row.id, _row_visible(child, link_visible)),
            ),
        )
    )
    if found is None:
        raise NotFoundError("Agent session not found")
    return found


async def visible_row_ids(session: AsyncSession, project: Project, viewer: User, ids: Iterable[int]) -> set[int]:
    """The ids among *ids* that :func:`get_for_project` would open for *viewer* (one query)."""
    wanted = list({i for i in ids if i is not None})
    if not wanted:
        return set()
    link_visible = await visible_link_clause(session, viewer, project)
    row = AgentWorkSession
    child = aliased(AgentWorkSession, name="visible_child")
    found = await session.execute(
        select(row.id).where(
            row.id.in_(wanted),
            or_(
                _row_visible(row, link_visible),
                exists().where(child.parent_id == row.id, _row_visible(child, link_visible)),
            ),
        )
    )
    return set(found.scalars().all())


async def children_of(
    session: AsyncSession, project: Project, viewer: User, row: AgentWorkSession
) -> tuple[list[AgentWorkSession], int]:
    """The visible direct children of *row* (its subagents and child client sessions), newest first.

    At most :data:`CHILDREN_ON_PAGE`; returns ``(children, visible total)`` in one query.
    """
    link_visible = await visible_link_clause(session, viewer, project)
    child = AgentWorkSession
    rows = (
        await session.execute(
            select(child, func.count().over())
            .where(child.parent_id == row.id, child.id != row.id, _row_visible(child, link_visible))
            .order_by(child.last_activity_at.desc(), child.id.desc())
            .limit(CHILDREN_ON_PAGE)
        )
    ).all()
    return [r[0] for r in rows], int(rows[0][1]) if rows else 0


async def main_row_of(session: AsyncSession, row: AgentWorkSession) -> AgentWorkSession:
    """The main row of *row*'s client session: itself for a main row, its parent for a subagent."""
    if row.thread_kind != THREAD_SUBAGENT or row.parent_id is None:
        return row
    parent = await session.get(AgentWorkSession, row.parent_id)
    return parent or row


async def connections_of(session: AsyncSession, main_row: AgentWorkSession) -> list[ConnectionView]:
    """The connection windows of a main row, most recently active first (one query)."""
    rows = (
        await session.execute(
            select(AgentSession, AgentWorkSessionConnection.match, AgentWorkSessionConnection.evidence)
            .join(AgentWorkSessionConnection, AgentWorkSessionConnection.agent_session_id == AgentSession.id)
            .where(AgentWorkSessionConnection.work_session_id == main_row.id)
            .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
        )
    ).all()
    return [
        ConnectionView(
            id=window.id,
            client_type=window.client_type,
            client_name=window.client_name,
            client_version=window.client_version,
            match=match,
            evidence=int(evidence or 0),
            started_at=window.started_at,
            last_activity_at=window.last_activity_at,
            ended_at=window.ended_at,
            tool_call_count=window.tool_call_count,
        )
        for window, match, evidence in rows
    ]


async def sessions_of_window(session: AsyncSession, window_id: int) -> list[int]:
    """The rows a connection window belongs to (its connections), most recently active first."""
    rows = await session.execute(
        select(AgentWorkSession.id)
        .join(AgentWorkSessionConnection, AgentWorkSessionConnection.work_session_id == AgentWorkSession.id)
        .where(AgentWorkSessionConnection.agent_session_id == window_id)
        .order_by(AgentWorkSession.last_activity_at.desc(), AgentWorkSession.id.desc())
    )
    return list(rows.scalars().all())


def client_key(row: AgentWorkSession) -> ClientKey | None:
    """The ``(user, client session id)`` usage and activity rows name *row*'s client session by; none without one."""
    if row.external_session_id is None:
        return None
    return (row.user_id, row.external_session_id)


def is_connection_only(row: AgentWorkSession) -> bool:
    return row.identity == IDENTITY_CONNECTION


# ---------------------------------------------------------------------------
# Work activity per thread
# ---------------------------------------------------------------------------


def _union_seconds(segments: list[Segment]) -> int:
    total = 0.0
    end: datetime | None = None
    start: datetime | None = None
    for segment in sorted(segments, key=lambda s: (s.start, s.end)):
        if end is None or segment.start > end:
            if start is not None and end is not None:
                total += (end - start).total_seconds()
            start, end = segment.start, segment.end
        elif segment.end > end:
            end = segment.end
    if start is not None and end is not None:
        total += (end - start).total_seconds()
    return int(total)


#: A thread of a client session: ``(user id, client session id, thread)``, thread ``None`` for the main thread.
ThreadKey = tuple[int, str, str | None]


def _thread_key(activity: AgentWorkActivity) -> ThreadKey:
    thread = activity.thread if activity.thread_kind == THREAD_SUBAGENT and activity.thread else None
    return (activity.user_id, activity.external_session_id, thread)


async def _activity_where(session: AsyncSession, viewer: User, project: Project) -> list[ColumnElement[bool]]:
    """Activity rows of *project* the reader may read, never of an issue they cannot see."""
    from specivo.services.ai_usage_service import AiUsageService

    where: list[ColumnElement[bool]] = [
        AiUsageEntry.project_id == project.id,
        AiUsageEntry.excluded_at.is_(None),
    ]
    rules = await AiUsageService().visible_entries_clause(session, viewer, project)
    if rules is not None:
        where.append(rules)
    issues = await visible_issue_ids(session, viewer, project)
    if issues is not None:
        where.append(or_(AiUsageEntry.issue_id.is_(None), AiUsageEntry.issue_id.in_(issues)))
    return where


async def work_by_thread(
    session: AsyncSession, viewer: User, project: Project, keys: Iterable[ClientKey]
) -> tuple[dict[ThreadKey, ThreadWork], dict[ClientKey, ThreadWork]]:
    """The visible work activity of the client sessions *keys*, per thread and per session (one query).

    Bounded to :data:`MAX_ACTIVITY_ROWS` rows, the newest days first.
    """
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}, {}
    where = await _activity_where(session, viewer, project)
    rows = (
        (
            await session.execute(
                select(AgentWorkActivity)
                .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
                .where(tuple_(AgentWorkActivity.user_id, AgentWorkActivity.external_session_id).in_(wanted), *where)
                .order_by(AgentWorkActivity.usage_date.desc(), AgentWorkActivity.id.desc())
                .limit(MAX_ACTIVITY_ROWS)
            )
        )
        .scalars()
        .all()
    )
    by_thread: dict[ThreadKey, list[AgentWorkActivity]] = defaultdict(list)
    by_session: dict[ClientKey, list[AgentWorkActivity]] = defaultdict(list)
    for activity in rows:
        by_thread[_thread_key(activity)].append(activity)
        by_session[(activity.user_id, activity.external_session_id)].append(activity)
    return (
        {key: _work_of(items) for key, items in by_thread.items()},
        {key: _work_of(items) for key, items in by_session.items()},
    )


def _work_of(rows: list[AgentWorkActivity]) -> ThreadWork:
    from specivo.services.agent_work_summary import totals_of

    totals = totals_of(rows)
    segments = [segment for row in rows for segment in _segments(row)]
    return ThreadWork(
        runs=totals.runs,
        files_changed=totals.files_changed,
        test_runs=totals.test_runs,
        test_runs_failed=totals.test_runs_failed,
        rows=len(rows),
        span_seconds=_union_seconds(segments),
        first_at=min((s.start for s in segments), default=None),
        last_at=max((s.end for s in segments), default=None),
    )


def thread_key_of(row: AgentWorkSession) -> ThreadKey | None:
    """The key :func:`work_by_thread` files *row*'s thread under; none for a "connection only" row."""
    if row.external_session_id is None:
        return None
    return (row.user_id, row.external_session_id, row.thread if row.thread_kind == THREAD_SUBAGENT else None)


async def measured_by_session(
    session: AsyncSession, viewer: User, project: Project, keys: Iterable[ClientKey]
) -> dict[ClientKey, AgentTotals]:
    """Measured agent time of each client session of *keys* in *project*, as *viewer* may read it.

    The rules of ``AgentTimeService.for_session``: the AI usage rules, never
    an entry of an issue the reader cannot see, entries without an issue
    count. Two grouped queries for the whole page (sums and wall clocks).
    """
    from specivo.services.agent_time_service import AgentTimeService
    from specivo.services.ai_usage_service import AiUsageService

    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}
    where: list[ColumnElement[bool]] = [
        AiUsageEntry.project_id == project.id,
        tuple_(AiUsageEntry.user_id, AiUsageEntry.external_session_id).in_(wanted),
    ]
    issues = await visible_issue_ids(session, viewer, project)
    if issues is not None:
        where.append(or_(AiUsageEntry.issue_id.is_(None), AiUsageEntry.issue_id.in_(issues)))
    rules = await AiUsageService().visible_entries_clause(session, viewer, project)
    if rules is not None:
        where.append(rules)
    grouped = await AgentTimeService().grouped(
        session,
        where,
        [AiUsageEntry.user_id.expression, AiUsageEntry.external_session_id.expression],
        with_total=False,
    )
    return {(int(key[0]), str(key[1])): totals for key, totals in grouped.groups.items()}


# ---------------------------------------------------------------------------
# Hidden issues in the steps
# ---------------------------------------------------------------------------


async def hidden_steps_clause(session: AsyncSession, viewer: User, project: Project) -> ColumnElement[bool] | None:
    """A predicate on ``security_audit_logs`` leaving out the steps that name an issue *viewer* cannot see.

    A step names an issue by its key in ``details.issue_ref`` (or
    ``issue_to_key``). ``None`` when the reader sees every issue of the project.
    """
    from specivo.models.security_audit import SecurityAuditLog
    from specivo.services.issue_service import IssueService

    clause = await IssueService().project_visible_issues_clause(session, viewer, project)
    if clause is None:
        return None
    key = func.concat(Issue.project_key, literal("-"), Issue.sequence_number)
    refs = [func.upper(SecurityAuditLog.details[name].astext) for name in ("issue_ref", "issue_to_key")]
    # COALESCE: the visibility clause is NULL, not false, for a row with NULL columns (no assignee).
    hidden = select(literal(1)).where(
        Issue.project_id == project.id, not_(func.coalesce(clause, false())), key.in_(refs)
    )
    return not_(exists(hidden))


__all__ = [
    "CHILDREN_PER_PARENT",
    "Account",
    "ConnectionView",
    "LinkView",
    "Member",
    "ThreadWork",
    "Tree",
    "TreePage",
    "WorkSessionFilters",
    "children_of",
    "client_key",
    "connections_of",
    "filters_for",
    "get_for_project",
    "hidden_steps_clause",
    "links_of",
    "list_for_project",
    "main_row_of",
    "measured_by_session",
    "sessions_of_window",
    "visible_link_clause",
    "visible_row_ids",
    "work_by_thread",
]
