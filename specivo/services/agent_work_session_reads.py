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
from datetime import date, datetime, timedelta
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
    literal_column,
    not_,
    or_,
    select,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.exceptions import NotFoundError
from specivo.core.sql_ids import id_in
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
    from specivo.services.agent_session_steps import StepWindows
    from specivo.services.agent_time_service import AgentTotals

#: Children of one parent loaded with a page of the list; the session page has them all.
CHILDREN_PER_PARENT = 50
#: Children (direct ones) a session page lists.
CHILDREN_ON_PAGE = 500
#: Work activity rows read per client session for the list and a session page's subagents (newest days first).
ACTIVITY_ROWS_PER_SESSION = 300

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


#: Public name of :func:`_row_visible`, for the other readers of the read model.
row_visible = _row_visible


def _visible_or_below(row: Any, link_visible: ColumnElement[bool]) -> ColumnElement[bool]:
    """*row* has a visible link, or a row up to two levels below it has (it is then shown as a stub).

    Two levels cover a parent, its child client sessions and their subagents;
    a deeper row reaches the reader through the list's tree.
    """
    child = aliased(AgentWorkSession, name="below_child")
    grandchild = aliased(AgentWorkSession, name="below_grandchild")
    return or_(
        _row_visible(row, link_visible),
        exists().where(child.parent_id == row.id, _row_visible(child, link_visible)),
        exists().where(
            child.parent_id == row.id,
            grandchild.parent_id == child.id,
            _row_visible(grandchild, link_visible),
        ),
    )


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
    #: Which sources name the link: ``usage``, ``activity``, ``mark`` (``steps`` is the caller's to add).
    via: tuple[str, ...] = ()


@dataclass
class ThreadWork:
    """What one thread (or a whole client session) did on the agent's machine, from visible activity rows."""

    runs: int = 0
    files_changed: int = 0
    test_runs: int = 0
    test_runs_failed: int = 0
    rows: int = 0
    #: Older rows of the session were left out (:data:`ACTIVITY_ROWS_PER_SESSION`): the numbers are low.
    truncated: bool = False
    #: Length of the union of the thread's timeline spans, in seconds: its time "about".
    span_seconds: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None
    #: The sum of the rows' measured ``active_seconds`` when every row has it and none was left out; else ``None``.
    active_seconds: int | None = None
    #: The rows' usage by model (optional record field ``models``), per UTC day:
    #: ``{(day, model): {"requests": n, "tokens": {class: n}}}``; empty when no row has any.
    usage: dict[tuple[date, str], dict[str, Any]] = field(default_factory=dict)


@dataclass
class Member:
    """One row of a tree as a reader sees it: the row, its visible links, its state."""

    row: AgentWorkSession
    links: list[LinkView] = field(default_factory=list)
    #: The row has a link to the issue of the list's issue filter (role worked).
    matched: bool = False
    #: A subagent whose main row has no visible link: it shares nothing with that row, not even
    #: the steps of its connections assigned to it.
    main_stub: bool = False
    #: Its level in the list's tree: 0 for a root, 1 below it, 2 for a subagent a subagent started, and so on.
    depth: int = 0

    @property
    def id(self) -> int:
        return self.row.id

    @property
    def is_subagent(self) -> bool:
        return self.row.thread_kind == THREAD_SUBAGENT

    @property
    def steps_shown(self) -> bool:
        """Its steps may be shown: the row counts them (``steps_basis``) and they are not a stub main row's."""
        return self.row.steps_basis != "none" and not self.main_stub

    @property
    def step_count(self) -> int:
        """Specivo steps counted over the visible links only (none for a subagent of a stub main row)."""
        if self.main_stub:
            return 0
        return sum(link.step_count for link in self.links)

    @property
    def started_at(self) -> datetime:
        """The first visible link's first evidence; the row's own start without links."""
        return min((link.first_at for link in self.links), default=self.row.started_at)

    @property
    def last_activity_at(self) -> datetime:
        return max((link.last_at for link in self.links), default=self.row.last_activity_at)

    def state(self, now: datetime | None = None) -> str:
        """``running`` (visible work within the session timeout, not ended), ``completed`` (ended) or ``idle``.

        Taken from the visible links only, so a hidden part's activity never shows; a row without a
        visible link of its own (a stub) is never running by itself.
        """
        if not self.links:
            return STATE_IDLE  # a stub: its own end and activity are not the reader's to see
        if self.row.ended_at is not None:
            return STATE_COMPLETED
        if self.links and ((now or utcnow()) - self.last_activity_at).total_seconds() < _timeout_seconds():
            return STATE_RUNNING
        return STATE_IDLE

    def state_ignoring_end(self, now: datetime | None = None) -> str:
        """``running`` or ``idle`` from the visible links alone, for a row whose end is not the reader's to see."""
        if self.links and ((now or utcnow()) - self.last_activity_at).total_seconds() < _timeout_seconds():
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
        """The tree's state: running when any loaded member's visible work is, else the root's."""
        now = now or utcnow()
        # A stub root's own end is not the reader's to see: only its visible members decide.
        open_root = self.stub or self.root.row.ended_at is None
        if open_root and any(m.state(now) == STATE_RUNNING for m in self.members):
            return STATE_RUNNING
        return self.root.state(now)

    @property
    def _shown(self) -> list[Member]:
        # Times come from members with a visible link only: a stub's own times are not the reader's to see.
        return [member for member in self.members if member.links]

    @property
    def last_activity_at(self) -> datetime | None:
        return max((member.last_activity_at for member in self._shown), default=None)

    @property
    def started_at(self) -> datetime | None:
        return min((member.started_at for member in self._shown), default=None)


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
    #: Matched by marks to several client sessions: only its steps within the session's own span are its.
    shared: bool = False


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


def _filter_conditions(
    filters: WorkSessionFilters, root: Any, link_visible: ColumnElement[bool]
) -> list[ColumnElement[bool]]:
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
        out.append(
            exists().where(
                member.root_id == root.id,
                member.external_session_id == filters.external_session_id,
                # Only a member the reader sees: a hidden member's client session id cannot be probed.
                _row_visible(member, link_visible),
            )
        )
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
    conditions = [
        root.id == root.root_id,
        _tree_visible(root, link_visible),
        *_filter_conditions(filters, root, link_visible),
    ]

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
    for row, login, display_name, is_sa, matches, client_type in rows:
        root_member = _member(row, links, filters.issue_id)
        kids = nest(root_member, [_member(child, links, filters.issue_id) for child in children.get(row.id, [])])
        _mark_main_stubs([root_member, *kids], links)
        trees.append(
            Tree(
                root=root_member,
                account=Account(login=login, display_name=display_name or login, is_service_account=bool(is_sa)),
                stub=not root_member.links,
                children=kids,
                child_total=child_totals.get(row.id, 0),
                matches=tuple(sorted(m for m in (matches or []) if m)),
                client_type=client_type,
            )
        )
    return TreePage(trees, total, subagent_total, has_reporter)


def main_id_of(row: AgentWorkSession) -> int:
    """The id of *row*'s client session's main row: itself for a main row, ``main_id`` for a subagent.

    A subagent's parent may be another subagent (the thread that started it); ``main_id`` is always the main
    row. Rows written before it existed fall back to ``parent_id``.
    """
    if row.thread_kind != THREAD_SUBAGENT:
        return row.id
    return row.main_id or row.parent_id or row.id


def _mark_main_stubs(members: list[Member], links: dict[int, list[LinkView]]) -> None:
    """Flag the subagents among *members* whose main row has no visible link.

    A main row that was not loaded (its links unknown) counts as a stub: its steps are not shown.
    """
    for member in members:
        if member.is_subagent:
            member.main_stub = not links.get(main_id_of(member.row))


def nest(root: Member, children: list[Member]) -> list[Member]:
    """*children* in tree order, each followed by the children below it, with ``depth`` set.

    A child whose parent is not among them (the root, or a row the reader does not see) is placed directly
    under the root. Siblings keep their order in *children*.
    """
    loaded = {member.id for member in children}
    below: dict[int, list[Member]] = defaultdict(list)
    for member in children:
        parent = member.row.parent_id
        below[parent if parent in loaded and parent != member.id else root.id].append(member)
    ordered: list[Member] = []
    seen: set[int] = set()
    stack = [(member, 1) for member in reversed(below[root.id])]
    while stack:
        member, depth = stack.pop()
        if member.id in seen:  # pragma: no cover - parent ids never form a cycle
            continue
        seen.add(member.id)
        member.depth = depth
        ordered.append(member)
        stack += [(child, depth + 1) for child in reversed(below.get(member.id, []))]
    # A loop of parent ids (never written by the rebuild) would leave rows out: keep them, under the root.
    for member in children:
        if member.id not in seen:  # pragma: no cover
            member.depth = 1
            ordered.append(member)
    return ordered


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
        .where(id_in(child.root_id, root_ids), child.id != child.root_id, _row_visible(child, link_visible))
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
                via=tuple(
                    name
                    for name, flag in (
                        ("usage", link.via_usage),
                        ("activity", link.via_activity),
                        ("mark", link.via_mark),
                    )
                    if flag
                ),
            )
        )
    return out


# ---------------------------------------------------------------------------
# One session
# ---------------------------------------------------------------------------


async def get_for_project(session: AsyncSession, project: Project, row_id: int, viewer: User) -> AgentWorkSession:
    """Row *row_id* if *viewer* may see it in *project*; ``NotFoundError`` otherwise.

    Visible: a visible link of its own, or (a parent shown as a stub) one
    below it (:func:`_visible_or_below`); a root also when any member of its
    tree has one, as the list shows it. A row of another project, one whose
    links are all hidden and one that does not exist look the same.
    """
    found = await visible_row_ids(session, project, viewer, [row_id])
    row = await session.get(AgentWorkSession, row_id) if found else None
    if row is None:
        raise NotFoundError("Agent session not found")
    return row


async def visible_row_ids(session: AsyncSession, project: Project, viewer: User, ids: Iterable[int]) -> set[int]:
    """The ids among *ids* that :func:`get_for_project` would open for *viewer* (one query)."""
    wanted = list({i for i in ids if i is not None})
    if not wanted:
        return set()
    link_visible = await visible_link_clause(session, viewer, project)
    row = AgentWorkSession
    found = await session.execute(
        select(row.id).where(
            row.id.in_(wanted),
            or_(_visible_or_below(row, link_visible), and_(row.id == row.root_id, _tree_visible(row, link_visible))),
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
            .where(child.parent_id == row.id, child.id != row.id, _visible_or_below(child, link_visible))
            .order_by(child.last_activity_at.desc(), child.id.desc())
            .limit(CHILDREN_ON_PAGE)
        )
    ).all()
    return [r[0] for r in rows], int(rows[0][1]) if rows else 0


async def times_below(
    session: AsyncSession, link_visible: ColumnElement[bool], row: AgentWorkSession
) -> tuple[datetime, datetime] | None:
    """The first and last visible link evidence below *row* (one query); ``None`` without any.

    The times a stub (a row with no visible link of its own) shows instead of
    its own: those of its children and grandchildren (the depth
    :func:`_visible_or_below` opens a stub for) and, for a root, of its whole tree.
    """
    child = aliased(AgentWorkSession, name="times_child")
    middle = aliased(AgentWorkSession, name="times_middle")
    below = select(child.id).where(
        or_(child.parent_id == row.id, child.parent_id.in_(select(middle.id).where(middle.parent_id == row.id)))
    )
    scope: ColumnElement[bool] = AgentWorkSessionIssue.work_session_id.in_(below)
    if row.id == row.root_id:
        scope = or_(scope, AgentWorkSessionIssue.root_id == row.id)
    first, last = (
        await session.execute(
            select(func.min(AgentWorkSessionIssue.first_at), func.max(AgentWorkSessionIssue.last_at)).where(
                scope, link_visible
            )
        )
    ).one()
    return (first, last) if first is not None and last is not None else None


@dataclass
class SessionScope:
    """What one session page (web or REST) may show of row *row*, decided once for both.

    ``stub``: *row* has no visible link of its own, so it shows nothing of its
    own (:func:`own_fields`), only its visible descendants' ``times``.
    ``main_stub``: the main row of its client session has none (a subagent of
    a stub), so its client, connections and steps are not shown either.
    ``connections`` is empty in both cases.
    """

    link_visible: ColumnElement[bool]
    row: AgentWorkSession
    main: AgentWorkSession
    links: dict[int, list[LinkView]]
    stub: bool
    main_stub: bool
    connections: list[ConnectionView]
    times: tuple[datetime, datetime] | None

    @property
    def own(self) -> OwnFields:
        return own_fields(self.row, stub=self.stub, main_stub=self.main_stub)

    @property
    def main_own(self) -> OwnFields:
        return own_fields(self.main, stub=self.stub or self.main_stub)

    @property
    def shows_own_work(self) -> bool:
        """Time, usage, activity and steps of the client session may be shown."""
        return not self.stub and not self.main_stub

    @property
    def step_windows(self) -> StepWindows:
        """The windows whose audit rows are the session's steps (none when they may not be shown)."""
        from specivo.services.agent_session_steps import StepWindows, step_windows

        if not self.shows_own_work:
            return StepWindows()
        return step_windows(
            [(c.id, c.shared) for c in self.connections], self.main.started_at, self.main.last_activity_at
        )


async def session_scope(
    session: AsyncSession,
    project: Project,
    viewer: User,
    row: AgentWorkSession,
    extra_link_ids: Iterable[int] = (),
) -> SessionScope:
    """The :class:`SessionScope` of *row* for *viewer*; *extra_link_ids* adds rows whose links are read too."""
    link_visible = await visible_link_clause(session, viewer, project)
    main = await main_row_of(session, row)
    links = await links_of(session, link_visible, [row.id, main.id, *extra_link_ids])
    stub = not links.get(row.id)
    main_stub = not links.get(main.id)
    connections = [] if stub or main_stub else await connections_of(session, main, viewer, project)
    times = await times_below(session, link_visible, row) if stub else None
    return SessionScope(link_visible, row, main, links, stub, main_stub, connections, times)


@dataclass(frozen=True)
class OwnFields:
    """What only a row itself knows: blank for a stub, which the reader sees only as an outline.

    Every web and REST view of a session or child row takes these fields from :func:`own_fields`.
    """

    client_name: str | None
    client_version: str | None
    tool_slug: str | None
    external_session_id: str | None
    agent_type: str | None
    thread: str | None
    parent_external_session_id: str | None


def own_fields(row: AgentWorkSession, *, stub: bool, main_stub: bool = False) -> OwnFields:
    """*row*'s own fields, or none of them for a *stub* (a row without a visible link of its own).

    *main_stub*: *row* is a subagent whose main row is a stub; the client,
    tool and client session id it shares with that row are the stub's, so
    they are left out too.
    """
    if stub:
        return OwnFields(None, None, None, None, None, None, None)
    # A subagent shares its client, tool and client session id with its main row: the stub's, if that is one.
    shared = main_stub and row.thread_kind == THREAD_SUBAGENT
    return OwnFields(
        client_name=None if shared else row.client_name,
        client_version=None if shared else row.client_version,
        tool_slug=None if shared else row.tool_slug,
        external_session_id=None if shared else row.external_session_id,
        agent_type=row.agent_type,
        thread=row.thread if row.thread_kind == THREAD_SUBAGENT else None,
        parent_external_session_id=row.parent_external_session_id,
    )


@dataclass(frozen=True)
class ParentView:
    """The parent of a session as a reader may see it: ``own`` is blank when it is a stub.

    ``main_stub``: the parent is a subagent whose main row is a stub, so ``own`` leaves out what it shares
    with that row (client, tool, client session id).
    """

    id: int
    own: OwnFields
    stub: bool
    main_stub: bool = False


async def parent_view(
    session: AsyncSession, project: Project, viewer: User, row: AgentWorkSession
) -> ParentView | None:
    """The parent of *row* when *viewer* may open it, else ``None`` (its id would name hidden work)."""
    if row.parent_id is None or not await visible_row_ids(session, project, viewer, [row.parent_id]):
        return None
    parent = await session.get(AgentWorkSession, row.parent_id)
    if parent is None:
        return None
    # A parent seen only as a stub keeps its client and client session id to itself; so does a subagent parent
    # whose main row is a stub (those fields are the main row's). Both rows' links in one query.
    link_visible = await visible_link_clause(session, viewer, project)
    main_id = main_id_of(parent)
    links = await links_of(session, link_visible, [parent.id, main_id])
    stub = not links.get(parent.id)
    main_stub = parent.thread_kind == THREAD_SUBAGENT and not links.get(main_id)
    return ParentView(
        id=parent.id, own=own_fields(parent, stub=stub, main_stub=main_stub), stub=stub, main_stub=main_stub
    )


async def main_row_of(session: AsyncSession, row: AgentWorkSession) -> AgentWorkSession:
    """The main row of *row*'s client session: itself for a main row, ``main_id`` for a subagent."""
    main_id = main_id_of(row)
    if main_id == row.id:
        return row
    main = await session.get(AgentWorkSession, main_id)
    return main or row


async def connections_of(
    session: AsyncSession, main_row: AgentWorkSession, viewer: User, project: Project
) -> list[ConnectionView]:
    """The connection windows of a main row, most recently active first (two queries).

    ``tool_call_count`` is each window's steps the reader sees in *project* (:func:`steps_per_window`).
    """
    rows = (
        await session.execute(
            select(
                AgentSession,
                AgentWorkSessionConnection.match,
                AgentWorkSessionConnection.evidence,
                # Written by the rebuild that matched the window, as it restricted the counts by it.
                AgentWorkSessionConnection.shared,
            )
            .join(AgentWorkSessionConnection, AgentWorkSessionConnection.agent_session_id == AgentSession.id)
            .where(AgentWorkSessionConnection.work_session_id == main_row.id)
            .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
        )
    ).all()
    from specivo.services.agent_session_steps import step_windows

    windows = step_windows(
        [(window.id, bool(is_shared)) for window, _m, _e, is_shared in rows],
        main_row.started_at,
        main_row.last_activity_at,
    )
    steps = await steps_per_window(session, viewer, project, windows)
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
            tool_call_count=steps.get(window.id, 0),
            shared=bool(is_shared),
        )
        for window, match, evidence, is_shared in rows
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


async def sessions_of_window_for(session: AsyncSession, project: Project, viewer: User, window_id: int) -> list[int]:
    """The rows of :func:`sessions_of_window` that have a visible link of their own in *project*.

    A stub (a row seen only for its visible children) keeps its connections to
    itself, so a window id never leads to one.
    """
    ids = await sessions_of_window(session, window_id)
    if not ids:
        return []
    links = await links_of(session, await visible_link_clause(session, viewer, project), ids)
    return [i for i in ids if links.get(i)]


async def steps_per_window(
    session: AsyncSession, viewer: User, project: Project, windows: StepWindows
) -> dict[int, int]:
    """The steps of each window of *windows* the reader sees in *project* (one grouped query).

    Counted as the steps timeline lists them: this project's audit rows and
    the project-less rows of project-free tools, without the rows that name
    an issue the reader cannot see, and of a shared window only those within
    the session's span. Not the windows' live call counters, which also count
    calls on hidden issues and in other projects.
    """
    from specivo.models.security_audit import SecurityAuditLog
    from specivo.services.agent_session_service import PROJECT_FREE_TOOLS
    from specivo.services.security_audit_service import project_rows_clause

    if windows.empty:
        return {}
    where = [windows.clause(), project_rows_clause(project.id, PROJECT_FREE_TOOLS, None)]
    hidden = await hidden_steps_clause(session, viewer)
    if hidden is not None:
        where.append(hidden)
    rows = await session.execute(
        select(SecurityAuditLog.agent_session_id, func.count())
        .where(*where)
        .group_by(SecurityAuditLog.agent_session_id)
    )
    return {int(window_id): int(count) for window_id, count in rows.all() if window_id is not None}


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

    At most :data:`ACTIVITY_ROWS_PER_SESSION` rows of each client session, the
    newest days first, so one busy session never starves the others of the
    page; a session cut by it is ``truncated``.
    """
    wanted = list(dict.fromkeys(keys))
    if not wanted:
        return {}, {}
    where = await _activity_where(session, viewer, project)
    ranked = (
        select(
            AgentWorkActivity.id.label("activity_id"),
            func.row_number()
            .over(
                partition_by=(AgentWorkActivity.user_id, AgentWorkActivity.external_session_id),
                order_by=(AgentWorkActivity.usage_date.desc(), AgentWorkActivity.id.desc()),
            )
            .label("rank"),
        )
        .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
        .where(tuple_(AgentWorkActivity.user_id, AgentWorkActivity.external_session_id).in_(wanted), *where)
        .subquery("ranked_activity")
    )
    found = (
        await session.execute(
            select(AgentWorkActivity, ranked.c.rank)
            .join(ranked, ranked.c.activity_id == AgentWorkActivity.id)
            .where(ranked.c.rank <= ACTIVITY_ROWS_PER_SESSION + 1)
        )
    ).all()
    cut = {(a.user_id, a.external_session_id) for a, rank in found if rank > ACTIVITY_ROWS_PER_SESSION}
    rows = [a for a, rank in found if rank <= ACTIVITY_ROWS_PER_SESSION]
    by_thread: dict[ThreadKey, list[AgentWorkActivity]] = defaultdict(list)
    by_session: dict[ClientKey, list[AgentWorkActivity]] = defaultdict(list)
    for activity in rows:
        by_thread[_thread_key(activity)].append(activity)
        by_session[(activity.user_id, activity.external_session_id)].append(activity)
    return (
        {key: _work_of(items, truncated=key[:2] in cut) for key, items in by_thread.items()},
        {key: _work_of(items, truncated=key in cut) for key, items in by_session.items()},
    )


def _work_of(rows: list[AgentWorkActivity], *, truncated: bool = False) -> ThreadWork:
    from specivo.services.agent_work_summary import totals_of

    totals = totals_of(rows)
    segments = [segment for row in rows for segment in _segments(row)]
    measured = [row.active_seconds for row in rows]
    return ThreadWork(
        runs=totals.runs,
        files_changed=totals.files_changed,
        test_runs=totals.test_runs,
        test_runs_failed=totals.test_runs_failed,
        rows=len(rows),
        truncated=truncated,
        span_seconds=_union_seconds(segments),
        first_at=min((s.start for s in segments), default=None),
        last_at=max((s.end for s in segments), default=None),
        # Exact only when every row measured it and none was cut by the row bound.
        active_seconds=sum(m for m in measured if m is not None)
        if rows and not truncated and None not in measured
        else None,
        usage=usage_by_model(rows),
    )


def usage_by_model(rows: Iterable[AgentWorkActivity]) -> dict[tuple[date, str], dict[str, Any]]:
    """The rows' ``thread_usage`` summed per UTC day and model: ``{(day, model): {"requests", "tokens"}}``."""
    from specivo.core.agent_activity_ingest import MODEL_TOKEN_CLASSES

    out: dict[tuple[date, str], dict[str, Any]] = {}
    for row in rows:
        for item in row.thread_usage or ():
            if not isinstance(item, dict) or not isinstance(item.get("model"), str):
                continue
            found = out.setdefault(
                (row.usage_date, item["model"]),
                {"requests": 0, "tokens": dict.fromkeys(MODEL_TOKEN_CLASSES, 0)},
            )
            found["requests"] += int(item.get("requests") or 0)
            tokens = item.get("tokens") or {}
            for name in MODEL_TOKEN_CLASSES:
                found["tokens"][name] += int(tokens.get(name) or 0)
    return out


#: Public names of :func:`_activity_where` and :func:`_work_of`, for the other readers of the read model.
activity_where = _activity_where
work_of = _work_of


def thread_key_of(row: AgentWorkSession) -> ThreadKey | None:
    """The key :func:`work_by_thread` files *row*'s thread under; none for a "connection only" row."""
    if row.external_session_id is None:
        return None
    return (row.user_id, row.external_session_id, row.thread if row.thread_kind == THREAD_SUBAGENT else None)


async def measured_by_session(
    session: AsyncSession,
    viewer: User,
    project: Project,
    keys: Iterable[ClientKey],
    issue_ids: Sequence[int] | None = None,
) -> dict[ClientKey, AgentTotals]:
    """Measured agent time of each client session of *keys* in *project*, as *viewer* may read it.

    The rules of ``AgentTimeService.for_session``: the AI usage rules, never
    an entry of an issue the reader cannot see, entries without an issue
    count. With *issue_ids*, only the entries on those issues. Two grouped
    queries for the whole page (sums and wall clocks).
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
    if issue_ids is not None:
        where.append(id_in(AiUsageEntry.issue_id, issue_ids))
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


#: Every string anywhere in an audit row's details (keys such as ``issue_ref``, ``issue``, ``target_ref``,
#: lists of keys): the ones shaped like an issue key are checked.
_DETAIL_STRINGS = '$.** ? (@.type() == "string")'
#: The numbers under the detail keys that hold issue ids (``issue_id``, ``issue``, ``issue_ids``, ``issues``).
_DETAIL_ISSUE_IDS = '$.keyvalue() ? (@.key like_regex "^issue(_id|_ids|s)?$").value.** ? (@.type() == "number")'
#: An issue key (``ACME-12``, also ``issue:ACME-12``), upper-cased: the project key and the number.
_ISSUE_KEY_RE = "^(?:ISSUE:)?([A-Z][A-Z0-9_]*)-([0-9]{1,9})$"


async def hidden_steps_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """A predicate on ``security_audit_logs`` leaving out the steps that name an issue *viewer* cannot see.

    Audit details name issues in many shapes: a key under ``issue_ref``,
    ``issue``, ``issue_to_key``, ``target_ref`` (``issue:ACME-12``) or a list
    of keys; an id under ``issue_id``, ``issue``, ``issue_ids`` or
    ``issues``; or the row's own ``resource_type = 'issue'`` and
    ``resource_id``. A row is left out when any string of its details that is
    shaped like an issue key resolves, directly or through an old key
    (``issue_ref_aliases``), to an existing issue the reader cannot see, when
    one of those ids is such an issue, or when its resource is. Keys that
    resolve to nothing name nothing and keep the row. Issues of every
    project count (a row of this project can name another project's issue).
    An issue in a project outside the authenticating API key's project limit
    counts as one the reader cannot see, whatever the account may see. A row
    naming a wiki page (``wiki:KEY/slug``) of a project whose wiki the reader
    may not read is left out too (``audit_hidden_pages``). ``None`` when the
    reader sees every issue and every wiki.
    """
    from specivo.services.api_key_scope import scope_clause
    from specivo.services.audit_hidden_pages import hidden_pages_clause
    from specivo.services.issue_service import IssueService

    pages = await hidden_pages_clause(session, viewer)
    clause = await IssueService().visible_issues_clause(session, viewer)
    # The key's limit is part of the visibility clause already; applied here too, so a project-free row
    # (``whoami``) can never name an issue outside the key's projects if that clause changes.
    limit = scope_clause(Issue.project_id)
    if limit is not None:
        clause = limit if clause is None else and_(clause, limit)
    if clause is None:
        return pages
    # COALESCE: the visibility clause is NULL, not false, for a row with NULL columns (no assignee).
    issues = not_(names_issue_clause(not_(func.coalesce(clause, false()))))
    return issues if pages is None else and_(issues, pages)


def names_issue_clause(issue_matches: ColumnElement[bool]) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names an existing issue for which *issue_matches* holds.

    *issue_matches* is a predicate on ``issues``. The shapes are those of
    :func:`hidden_steps_clause`: issue-key strings anywhere in the details
    (directly or through ``issue_ref_aliases``), ids under the issue id keys,
    and the row's own issue resource.
    """
    from sqlalchemy import Integer, Numeric, Text, cast
    from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH

    from specivo.models.issue import IssueRefAlias
    from specivo.models.security_audit import SecurityAuditLog

    strings = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_DETAIL_STRINGS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_strings")
    )
    parts = func.regexp_match(
        func.upper(strings.c.value.op("#>>")(literal_column("'{}'::text[]"))), _ISSUE_KEY_RE, type_=ARRAY(Text)
    )
    keys = (
        select(parts[1].label("project_key"), cast(parts[2], Integer).label("number"))
        .select_from(strings)
        .subquery("detail_keys")
    )
    by_key = exists().where(
        Issue.project_key == keys.c.project_key, Issue.sequence_number == keys.c.number, issue_matches
    )
    by_alias = exists().where(
        IssueRefAlias.old_project_key == keys.c.project_key,
        IssueRefAlias.old_sequence_number == keys.c.number,
        Issue.id == IssueRefAlias.issue_id,
        issue_matches,
    )
    named_by_key = exists(select(literal(1)).select_from(keys).where(or_(by_key, by_alias)))

    numbers = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_DETAIL_ISSUE_IDS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("detail_ids")
    )
    ids = (
        select(cast(numbers.c.value.op("#>>")(literal_column("'{}'::text[]")), Numeric).label("id"))
        .select_from(numbers)
        .subquery("detail_issue_ids")
    )
    named_by_id = exists(select(literal(1)).select_from(ids).where(exists().where(Issue.id == ids.c.id, issue_matches)))

    matching_ids = select(Issue.id).where(issue_matches)
    named_as_resource = and_(SecurityAuditLog.resource_type == "issue", SecurityAuditLog.resource_id.in_(matching_ids))
    return or_(named_by_key, named_by_id, func.coalesce(named_as_resource, false()))


def on_issues_clause(issue_ids: Sequence[int]) -> ColumnElement[bool]:
    """A predicate on ``security_audit_logs``: the row names one of *issue_ids*, or names no existing issue.

    The steps an issue's Agents tab shows of a session's connections. Combine
    it with :func:`hidden_steps_clause`: a row naming this issue and a hidden
    one is still left out.
    """
    from sqlalchemy import true

    return or_(names_issue_clause(id_in(Issue.id, issue_ids)), not_(names_issue_clause(true())))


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
    "names_issue_clause",
    "on_issues_clause",
    "row_visible",
    "links_of",
    "list_for_project",
    "main_row_of",
    "SessionScope",
    "session_scope",
    "OwnFields",
    "own_fields",
    "ParentView",
    "parent_view",
    "measured_by_session",
    "sessions_of_window",
    "sessions_of_window_for",
    "visible_link_clause",
    "visible_row_ids",
    "work_by_thread",
]
