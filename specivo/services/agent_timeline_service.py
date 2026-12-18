"""AgentTimelineService — what agents did for an issue: one block per agent session tree, from the issue links.

The blocks come from the agent sessions read model
(``specivo.services.agent_work_session_reads``): a tree (``root_id``) is the
issue's when a member of it has a link with role ``worked`` to the issue (or,
with the sub-issue switch, to a sub-issue the reader may see) that the reader
may see. One block per tree, newest work on the issue first.

Inside a block:

- the *members*: the rows of the tree linked to the issue that way (the
  parent when it worked here itself, each subagent or child session that
  did), each with its state, its time, work and steps on the issue;
- *other members*: how many other members of the tree the reader could see
  on the session page (a visible link of their own);
- *steps*: the audit rows of the members' connections that name the issue
  (or a visible sub-issue) or no issue, under the session page's rules
  (this project's rows and the project-less rows of ``PROJECT_FREE_TOOLS``,
  never a row naming an issue the reader cannot see);
- *cost*: the usage entries of the members' client sessions on the issue,
  under the AI usage rules;
- *work activity*: the members' threads' activity anchored on the issue.

The visibility rules are the session page's: a stub (a row without a visible
link of its own) shows nothing of its own (``own_fields``), and a subagent
whose main row is a stub shows nothing of what it shares with it: client,
client session id, connections, steps, time, usage.

Bounded: one page of blocks is a fixed number of queries, whatever the number
of sessions, members, steps or entries.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Text,
    and_,
    case,
    column,
    distinct,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
    union_all,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.constants import MAX_HIERARCHY_DEPTH
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import (
    ROLE_WORKED,
    THREAD_SUBAGENT,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_activity_service import AgentActivityService
from specivo.services.agent_session_service import PROJECT_FREE_TOOLS
from specivo.services.agent_work_summary import BlockActivity, block_activity, issue_split
from specivo.services.audit_issue_refs import issue_ids_derived, on_issues_clause
from specivo.services.security_audit_service import AuditEvent, project_rows_clause

if TYPE_CHECKING:
    from specivo.core.exchange import ConversionSummary
    from specivo.models.project import Project
    from specivo.services.agent_session_usage import ClientSession
    from specivo.services.agent_time_service import AgentTotals

#: Blocks per page of the issue's agent tab and REST list.
BLOCKS_PER_PAGE = 20
#: Members linked to the issue listed in one block; the session page has them all.
MEMBERS_SHOWN = 50
#: Steps shown in a block; the session's own page has them all.
STEPS_SHOWN = 30
#: Usage entries priced for one page of blocks.
MAX_COST_ENTRIES = 5000
#: Work activity rows read for one page of blocks (newest days first).
MAX_ACTIVITY_ROWS = 2000
#: Longest span of usage days one pricing covers (the spend report's own limit).
_MAX_COST_DAYS = 1100

AgentState = Literal["running", "completed", "interrupted", "idle"]
STATE_RUNNING: AgentState = "running"
STATE_COMPLETED: AgentState = "completed"
STATE_INTERRUPTED: AgentState = "interrupted"
STATE_IDLE: AgentState = "idle"

#: What a member is: the tree's root, a subagent thread, or a child client session.
MemberKind = Literal["main", "subagent", "session"]


@dataclass
class IssueMember:
    """One row of a block that worked on the issue, as the reader may see it."""

    row: AgentWorkSession
    #: Its visible links (all of them, for its state).
    links: list[reads.LinkView]
    #: Its visible links with role ``worked`` to the tab's issues.
    issue_links: list[reads.LinkView]
    is_root: bool
    #: A subagent whose main row (its client session's) has no visible link: shares nothing with it.
    main_stub: bool = False

    @property
    def id(self) -> int:
        return self.row.id

    @property
    def kind(self) -> MemberKind:
        if self.row.thread_kind == THREAD_SUBAGENT:
            return "subagent"
        return "main" if self.is_root else "session"

    @property
    def own(self) -> reads.OwnFields:
        # A listed member has a visible link of its own, so it is never a stub itself.
        return reads.own_fields(self.row, stub=False, main_stub=self.main_stub)

    @property
    def shows_own_work(self) -> bool:
        """Time, usage, activity and steps of its client session may be shown."""
        return not self.main_stub

    @property
    def client_key(self) -> reads.ClientKey | None:
        return reads.client_key(self.row) if self.shows_own_work else None

    @property
    def thread_key(self) -> reads.ThreadKey | None:
        """Its thread's key; a subagent keeps its own thread work even when its main row is a stub."""
        return reads.thread_key_of(self.row)

    @property
    def step_count(self) -> int:
        """Specivo steps on the tab's issues (the read model's per-link count); none of a stub main row's."""
        if self.main_stub:
            return 0
        return sum(link.step_count for link in self.issue_links)

    @property
    def first_at(self) -> datetime:
        return min(link.first_at for link in self.issue_links)

    @property
    def last_at(self) -> datetime:
        return max(link.last_at for link in self.issue_links)

    def state(self, now: datetime | None = None) -> str:
        return reads.Member(row=self.row, links=self.links).state(now)


@dataclass
class BlockCounters:
    """What a block's steps count: tool calls, approvals and how they were resolved, an interrupted end."""

    tool_calls: int = 0
    approvals_requested: int = 0
    #: Resolved approvals per choice (``approve``, ``deny``, ...; ``""`` when none was given).
    approvals_resolved: dict[str, int] = field(default_factory=dict)
    interrupted: bool = False


@dataclass
class AgentBlock:
    """One session tree of the issue: its root and the members that worked on the issue."""

    root: AgentWorkSession
    account: reads.Account
    #: The root has no visible link of its own: shown as an outline only (nothing of its own).
    stub: bool
    members: list[IssueMember]
    #: Members linked to the issue, also those beyond :data:`MEMBERS_SHOWN`.
    member_total: int
    #: Other members of the tree the reader may see on the session page.
    other_members: int = 0
    #: Connection windows whose steps the block shows (of the members' client sessions).
    window_ids: list[int] = field(default_factory=list)
    #: Client types of the root's connections (none for a stub).
    client_types: list[str] = field(default_factory=list)

    @property
    def id(self) -> int:
        return self.root.id

    @property
    def own(self) -> reads.OwnFields:
        return reads.own_fields(self.root, stub=self.stub)

    @property
    def first_at(self) -> datetime:
        return min(member.first_at for member in self.members)

    @property
    def last_at(self) -> datetime:
        return max(member.last_at for member in self.members)

    @property
    def ended_at(self) -> datetime | None:
        return None if self.stub else self.root.ended_at

    @property
    def client_keys(self) -> set[reads.ClientKey]:
        return {key for member in self.members if (key := member.client_key) is not None}

    def state(self, counters: BlockCounters | None = None, now: datetime | None = None) -> AgentState:
        """``running`` (a listed member's visible work is), else the root's end: ``interrupted``, ``completed``,
        or ``idle``. A stub root's end is not the reader's to see."""
        now = now or utcnow()
        if any(member.state(now) == STATE_RUNNING for member in self.members):
            return STATE_RUNNING
        if self.ended_at is not None:
            return STATE_INTERRUPTED if counters is not None and counters.interrupted else STATE_COMPLETED
        return STATE_IDLE


@dataclass
class BlockCost:
    """The usage of a block on the issue that the reader may read, priced in the project's reporting currency."""

    entries: int
    tokens: int
    currency: str
    marginal: ConversionSummary | None
    api_equivalent: ConversionSummary | None
    profiles: list[str] = field(default_factory=list)
    unattended: bool = False
    #: Entries were left out by a bound (:data:`MAX_COST_ENTRIES`, the longest priced span): the sum is low.
    truncated: bool = False


@dataclass
class StepRows:
    rows: list[SecurityAuditLog]
    total: int


@dataclass
class AgentPage:
    """One page of an issue's blocks with what the page shows of them (all keyed by the block's root id)."""

    blocks: list[AgentBlock]
    total: int
    offset: int
    limit: int
    issue_ids: list[int] = field(default_factory=list)
    counters: dict[int, BlockCounters] = field(default_factory=dict)
    steps: dict[int, StepRows] = field(default_factory=dict)
    #: ``None`` when the reader may not see AI usage cost in the project.
    costs: dict[int, BlockCost] | None = None
    #: The work activity on the issue the reader may read; blocks without any are missing.
    activities: dict[int, BlockActivity] = field(default_factory=dict)
    #: Work activity on the issue per thread (``reads.thread_key_of``) of the listed members.
    work: dict[reads.ThreadKey, reads.ThreadWork] = field(default_factory=dict)
    #: Measured agent time on the issue per client session of the listed members.
    measured: dict[reads.ClientKey, AgentTotals] = field(default_factory=dict)


def _issue_tree_ids(issue_id: int) -> Any:
    """A select of *issue_id* and every issue below it (one recursive CTE, bounded like the AI usage one)."""
    child = aliased(Issue)
    tree = (
        select(Issue.id.label("id"), literal(0).label("level"))
        .where(Issue.id == issue_id)
        .cte("agent_timeline_issue_tree", recursive=True)
    )
    tree = tree.union_all(
        select(child.id, tree.c.level + 1).where(child.parent_id == tree.c.id, tree.c.level < MAX_HIERARCHY_DEPTH)
    )
    return select(tree.c.id)


def _on_issues(issue_ids: Any, link_visible: ColumnElement[bool]) -> list[ColumnElement[bool]]:
    """The links that make a tree the issue's: role ``worked``, to one of *issue_ids*, visible to the reader."""
    return [id_in(AgentWorkSessionIssue.issue_id, issue_ids), AgentWorkSessionIssue.role == ROLE_WORKED, link_visible]


def _main_id(row: AgentWorkSession) -> int:
    """The main row of *row*'s client session: ``main_id`` for a subagent, itself otherwise."""
    return reads.main_id_of(row)


class AgentTimelineService:
    """Stateless reads of an issue's agent session blocks from the read model, with steps, cost and activity."""

    # ------------------------------------------------------------------
    # Blocks
    # ------------------------------------------------------------------

    async def issue_ids(self, session: AsyncSession, user: User, issue: Issue, include_subtree: bool) -> list[int]:
        """The issue and, with *include_subtree*, the sub-issues below it that *user* may see."""
        if not include_subtree:
            return [issue.id]
        from specivo.services.issue_service import IssueService

        stmt = select(Issue.id).where(Issue.id.in_(_issue_tree_ids(issue.id)))
        visibility = await IssueService().visible_issues_clause(session, user)
        if visibility is not None:
            stmt = stmt.where(or_(Issue.id == issue.id, visibility))
        return list((await session.execute(stmt)).scalars().all())

    async def block_count(
        self, session: AsyncSession, user: User, project: Project, issue: Issue, include_subtree: bool = True
    ) -> Any:
        """A scalar subquery: how many blocks the issue's Agents tab lists for *user* (the tab's count).

        No query of its own beyond the reader's visibility, so a page can put it in a query it runs anyway.
        """
        link_visible = await reads.visible_link_clause(session, user, project)
        ids: Any = _issue_tree_ids(issue.id) if include_subtree else [issue.id]
        return (
            select(func.count(distinct(AgentWorkSessionIssue.root_id)))
            .where(*_on_issues(ids, link_visible))
            .scalar_subquery()
        )

    async def page(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        issue: Issue,
        *,
        include_subtree: bool = False,
        offset: int = 0,
        limit: int = BLOCKS_PER_PAGE,
        with_cost: bool = True,
    ) -> AgentPage:
        """A page of the issue's blocks, newest work on the issue first, with everything the page shows of them.

        A page past the end is settled on the last page.
        """
        issue_ids = await self.issue_ids(session, user, issue, include_subtree)
        link_visible = await reads.visible_link_clause(session, user, project)
        on_issues = _on_issues(issue_ids, link_visible)
        root_ids, total, offset = await self._root_page(session, on_issues, offset, limit)
        if not root_ids:
            return AgentPage(blocks=[], total=total, offset=offset, limit=limit, issue_ids=issue_ids)
        blocks = await self._blocks(session, link_visible, on_issues, root_ids, set(issue_ids))
        page = AgentPage(blocks=blocks, total=total, offset=offset, limit=limit, issue_ids=issue_ids)
        page.steps, page.counters = await self.steps_for(session, user, project, blocks, issue_ids)
        page.costs = await self.cost_for(session, user, project, blocks, issue_ids) if with_cost else None
        page.activities, page.work = await self.activity_for(session, user, project, blocks, issue_ids)
        keys = [key for b in blocks for m in b.members if m.kind != "subagent" and (key := m.client_key) is not None]
        page.measured = await reads.measured_by_session(session, user, project, keys, issue_ids)
        return page

    async def _root_page(
        self, session: AsyncSession, on_issues: list[ColumnElement[bool]], offset: int, limit: int
    ) -> tuple[list[int], int, int]:
        """The page's roots (newest work on the issue first), how many there are, and the settled offset."""
        last = func.max(AgentWorkSessionIssue.last_at)

        async def at(start: int) -> list[Any]:
            stmt = (
                select(AgentWorkSessionIssue.root_id, func.count().over().label("total"))
                .where(*on_issues)
                .group_by(AgentWorkSessionIssue.root_id)
                .order_by(last.desc(), AgentWorkSessionIssue.root_id.desc())
                .offset(start)
                .limit(limit)
            )
            return list((await session.execute(stmt)).all())

        rows = await at(offset)
        if not rows and offset > 0:
            total = int(
                (
                    await session.execute(select(func.count(distinct(AgentWorkSessionIssue.root_id))).where(*on_issues))
                ).scalar_one()
            )
            if not total:
                return [], 0, 0
            offset = (total - 1) // limit * limit
            rows = await at(offset)
        if not rows:
            return [], 0, offset
        return [int(r[0]) for r in rows], int(rows[0][1]), offset

    async def _blocks(
        self,
        session: AsyncSession,
        link_visible: ColumnElement[bool],
        on_issues: list[ColumnElement[bool]],
        root_ids: list[int],
        issue_ids: set[int],
    ) -> list[AgentBlock]:
        """The blocks of *root_ids*, in that order (five queries for the page: roots, members, others, links,
        connections)."""
        roots = {
            row.id: (row, reads.Account(login=login, display_name=name or login, is_service_account=bool(is_sa)))
            for row, login, name, is_sa in (
                await session.execute(
                    select(AgentWorkSession, User.login, User.display_name, User.is_service_account)
                    .join(User, User.id == AgentWorkSession.user_id)
                    .where(AgentWorkSession.id.in_(root_ids))
                )
            ).all()
        }
        listed, member_totals = await self._listed(session, on_issues, root_ids)
        others = await self._other_counts(session, link_visible, on_issues, root_ids)
        main_ids = {_main_id(row) for rows in listed.values() for row in rows}
        member_ids = [row.id for rows in listed.values() for row in rows]
        links = await reads.links_of(session, link_visible, [*root_ids, *main_ids, *member_ids])

        blocks: list[AgentBlock] = []
        for root_id in root_ids:
            if root_id not in roots:  # pragma: no cover - a root deleted between the two reads
                continue
            root, account = roots[root_id]
            members = []
            for row in listed.get(root_id, []):
                own = links.get(row.id, [])
                members.append(
                    IssueMember(
                        row=row,
                        links=own,
                        issue_links=[link for link in own if link.role == ROLE_WORKED and link.issue_id in issue_ids],
                        is_root=row.id == root_id,
                        main_stub=row.thread_kind == THREAD_SUBAGENT and not links.get(_main_id(row)),
                    )
                )
            members = [m for m in members if m.issue_links]
            if not members:  # pragma: no cover - links changed between the reads
                continue
            members.sort(key=lambda m: (not m.is_root, -m.last_at.timestamp(), m.id))
            blocks.append(
                AgentBlock(
                    root=root,
                    account=account,
                    stub=not links.get(root_id),
                    members=members,
                    member_total=member_totals.get(root_id, len(members)),
                    other_members=others.get(root_id, 0),
                )
            )
        await self._connections(session, blocks)
        return blocks

    async def _listed(
        self, session: AsyncSession, on_issues: list[ColumnElement[bool]], root_ids: list[int]
    ) -> tuple[dict[int, list[AgentWorkSession]], dict[int, int]]:
        """The members of each tree linked to the issue, at most :data:`MEMBERS_SHOWN` each, and how many there are.

        The root first, then the most recent work on the issue.
        """
        member = AgentWorkSession
        on_issue = exists().where(AgentWorkSessionIssue.work_session_id == member.id, *on_issues)
        # Ranked by the last work on the issue (visible links), not the row's own activity, which counts
        # other and hidden issues too.
        last_here = (
            select(func.max(AgentWorkSessionIssue.last_at))
            .where(AgentWorkSessionIssue.work_session_id == member.id, *on_issues)
            .scalar_subquery()
        )
        ranked = (
            select(
                member.id.label("member_id"),
                func.row_number()
                .over(
                    partition_by=member.root_id,
                    order_by=(
                        case((member.id == member.root_id, 0), else_=1),
                        last_here.desc(),
                        member.id.desc(),
                    ),
                )
                .label("rank"),
                func.count().over(partition_by=member.root_id).label("total"),
            )
            .where(member.root_id.in_(root_ids), on_issue)
            .subquery("issue_members")
        )
        rows = (
            await session.execute(
                select(member, ranked.c.total)
                .join(ranked, ranked.c.member_id == member.id)
                .where(ranked.c.rank <= MEMBERS_SHOWN)
                .order_by(member.root_id, ranked.c.rank)
            )
        ).all()
        out: dict[int, list[AgentWorkSession]] = defaultdict(list)
        totals: dict[int, int] = {}
        for row, total in rows:
            out[row.root_id].append(row)
            totals[row.root_id] = int(total)
        return out, totals

    async def _other_counts(
        self,
        session: AsyncSession,
        link_visible: ColumnElement[bool],
        on_issues: list[ColumnElement[bool]],
        root_ids: list[int],
    ) -> dict[int, int]:
        """Per tree: the members below the root that the reader may see (a visible link of their own) and
        that did not work on the issue (one grouped query)."""
        other = aliased(AgentWorkSession, name="other_member")
        rows = await session.execute(
            select(other.root_id, func.count())
            .where(
                other.root_id.in_(root_ids),
                other.id != other.root_id,
                reads.row_visible(other, link_visible),
                not_(exists().where(AgentWorkSessionIssue.work_session_id == other.id, *on_issues)),
            )
            .group_by(other.root_id)
        )
        return {int(root_id): int(count) for root_id, count in rows.all()}

    async def _connections(self, session: AsyncSession, blocks: list[AgentBlock]) -> None:
        """Fill each block's windows (of its members' client sessions) and its root's client types (one query).

        A member whose main row is a stub adds no window, nor does a stub root.
        """
        mains_of: dict[int, set[int]] = defaultdict(set)
        for block in blocks:
            for member in block.members:
                if member.shows_own_work:
                    mains_of[_main_id(member.row)].add(block.id)
            if not block.stub:
                mains_of[block.root.id].add(block.id)
        if not mains_of:
            return
        rows = await session.execute(
            select(
                AgentWorkSessionConnection.work_session_id,
                AgentWorkSessionConnection.agent_session_id,
                AgentSession.client_type,
            )
            .join(AgentSession, AgentSession.id == AgentWorkSessionConnection.agent_session_id)
            .where(AgentWorkSessionConnection.work_session_id.in_(list(mains_of)))
            .order_by(AgentSession.last_activity_at.desc(), AgentSession.id.desc())
        )
        by_id = {block.id: block for block in blocks}
        member_mains = {block.id: {_main_id(m.row) for m in block.members if m.shows_own_work} for block in blocks}
        for work_session_id, window_id, client_type in rows.all():
            for block_id in mains_of[work_session_id]:
                block = by_id[block_id]
                if work_session_id in member_mains[block_id] and window_id not in block.window_ids:
                    block.window_ids.append(window_id)
                if work_session_id == block.root.id and client_type and client_type not in block.client_types:
                    block.client_types.append(client_type)

    # ------------------------------------------------------------------
    # Steps and counters
    # ------------------------------------------------------------------

    async def steps_for(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        blocks: Sequence[AgentBlock],
        issue_ids: Sequence[int],
        limit: int = STEPS_SHOWN,
    ) -> tuple[dict[int, StepRows], dict[int, BlockCounters]]:
        """The newest *limit* steps of each block and its counters (two queries for the page).

        A block's steps are the audit rows of the connections of its members' client sessions (the main
        rows of members that show their own work), as the session page shows them (this project's rows,
        the project-less rows of ``PROJECT_FREE_TOOLS``, none naming an issue the reader cannot see), that
        name one of *issue_ids* or no issue at all. The rows are filtered once (a materialized CTE) for
        both the newest steps and the counters; the second query loads the shown rows by id.
        """
        steps: dict[int, StepRows] = {block.id: StepRows([], 0) for block in blocks}
        counters: dict[int, BlockCounters] = {block.id: BlockCounters() for block in blocks}
        # Main rows, not windows, are sent: at most MEMBERS_SHOWN per block, whatever their windows.
        pairs = sorted(
            {(_main_id(member.row), block.id) for block in blocks for member in block.members if member.shows_own_work}
        )
        if not pairs:
            return steps, counters
        mains = values(column("main_id", BigInteger), column("block_id", BigInteger), name="block_mains").data(pairs)
        where: list[ColumnElement[bool]] = [
            project_rows_clause(project.id, PROJECT_FREE_TOOLS, None),
            on_issues_clause(issue_ids, derived=await issue_ids_derived(session)),
        ]
        hidden = await reads.hidden_steps_clause(session, user)
        if hidden is not None:
            where.append(hidden)
        audit = SecurityAuditLog
        resolved_event = audit.event_type == AuditEvent.AGENT_APPROVAL_RESOLVED.value
        filtered = (
            select(
                audit.id.label("audit_id"),
                mains.c.block_id,
                audit.created_at,
                audit.details["tool"].astext.is_not(None).label("is_tool"),
                (audit.event_type == AuditEvent.AGENT_APPROVAL_REQUESTED.value).label("is_requested"),
                resolved_event.label("is_resolved"),
                case((resolved_event, func.coalesce(audit.details["choice"].astext, "")), else_=None).label("choice"),
                and_(
                    audit.event_type == AuditEvent.AGENT_SESSION_ENDED.value,
                    audit.details["interrupted"].astext == "true",
                ).label("interrupted"),
            )
            .distinct()
            .select_from(audit)
            .join(AgentWorkSessionConnection, AgentWorkSessionConnection.agent_session_id == audit.agent_session_id)
            .join(mains, mains.c.main_id == AgentWorkSessionConnection.work_session_id)
            .where(*where)
            .cte("block_step_rows")
            .prefix_with("MATERIALIZED")
        )
        ranked = select(
            filtered.c.block_id,
            filtered.c.audit_id,
            func.row_number()
            .over(partition_by=filtered.c.block_id, order_by=(filtered.c.created_at.desc(), filtered.c.audit_id.desc()))
            .label("rank"),
            func.count().over(partition_by=filtered.c.block_id).label("total"),
        ).subquery("ranked_steps")
        shown = select(
            literal("row").label("kind"),
            ranked.c.block_id,
            ranked.c.audit_id,
            ranked.c.total,
            literal(None, Text()).label("choice"),
            literal(0).label("tools"),
            literal(0).label("requested"),
            literal(0).label("resolved"),
            literal(False).label("interrupted"),
        ).where(ranked.c.rank <= limit)
        counted = select(
            literal("count"),
            filtered.c.block_id,
            literal(None, BigInteger()),
            literal(None, BigInteger()),
            filtered.c.choice,
            func.count().filter(filtered.c.is_tool),
            func.count().filter(filtered.c.is_requested),
            func.count().filter(filtered.c.is_resolved),
            func.bool_or(filtered.c.interrupted),
        ).group_by(filtered.c.block_id, filtered.c.choice)
        shown_rows: list[tuple[int, int]] = []
        for kind, block_id, audit_id, total, choice, tools, requested, resolved, interrupted in (
            await session.execute(union_all(shown, counted))
        ).all():
            block_id = int(block_id)
            if kind == "row":
                shown_rows.append((int(audit_id), block_id))
                steps[block_id].total = int(total)
                continue
            counter = counters[block_id]
            counter.tool_calls += int(tools or 0)
            counter.approvals_requested += int(requested or 0)
            counter.interrupted = counter.interrupted or bool(interrupted)
            if choice is not None and resolved:
                counter.approvals_resolved[choice] = counter.approvals_resolved.get(choice, 0) + int(resolved)
        if shown_rows:
            rows = (
                (await session.execute(select(audit).where(audit.id.in_({audit_id for audit_id, _b in shown_rows}))))
                .scalars()
                .all()
            )
            by_id = {row.id: row for row in rows}
            # A row shown in two blocks (a window shared by two trees) is loaded once and listed in both.
            per_block: dict[int, list[tuple[datetime, int, SecurityAuditLog]]] = defaultdict(list)
            for audit_id, block_id in shown_rows:
                if (row := by_id.get(audit_id)) is not None:
                    per_block[block_id].append((row.created_at, row.id, row))
            for block_id, items in per_block.items():
                steps[block_id].rows = [
                    row for _at, _id, row in sorted(items, key=lambda i: (i[0], i[1]), reverse=True)
                ]
        return steps, counters

    # ------------------------------------------------------------------
    # Cost
    # ------------------------------------------------------------------

    async def cost_for(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        blocks: Sequence[AgentBlock],
        issue_ids: Sequence[int],
    ) -> dict[int, BlockCost]:
        """The priced usage on *issue_ids* of each block's client sessions that *user* may read in *project*.

        An entry belongs to a block by its client session (``user_id`` and
        ``external_session_id`` of a listed member that shows its own work).
        Excluded entries are left out. Marginal spend and the API-equivalent
        value come from ``AiSpendReportService.entry_spend`` in the project's
        reporting currency, without seat cost. Blocks without usage are
        missing from the map.
        """
        from specivo.services.ai_spend_report_service import AiSpendReportService, fold_rows
        from specivo.services.ai_usage_service import AiUsageService
        from specivo.services.currency_service import reporting_currency_for

        block_of = {key: block.id for block in blocks for key in block.client_keys}
        if not block_of:
            return {}
        conditions: list[ColumnElement[bool]] = [
            tuple_(AiUsageEntry.user_id, AiUsageEntry.external_session_id).in_(list(block_of)),
            AiUsageEntry.project_id == project.id,
            id_in(AiUsageEntry.issue_id, list(issue_ids)),
            AiUsageEntry.excluded_at.is_(None),
        ]
        visible = await AiUsageService().visible_entries_clause(session, user, project)
        if visible is not None:
            conditions.append(visible)
        stmt = (
            select(
                AiUsageEntry.user_id,
                AiUsageEntry.external_session_id,
                AiUsageEntry.id,
                AiUsageEntry.usage_date,
                AiUsageEntry.profile,
                AiUsageEntry.unattended,
            )
            .where(*conditions)
            .order_by(AiUsageEntry.usage_date.desc(), AiUsageEntry.id.desc())
            .limit(MAX_COST_ENTRIES)
        )
        rows = (await session.execute(stmt)).all()
        if not rows:
            return {}
        last_day: date = max(r[3] for r in rows)
        first_allowed = last_day - timedelta(days=_MAX_COST_DAYS - 1)
        entries_of: dict[int, set[int]] = defaultdict(set)
        profiles: dict[int, set[str]] = defaultdict(set)
        unattended: dict[int, bool] = defaultdict(bool)
        days: list[date] = []
        cut_all = len(rows) >= MAX_COST_ENTRIES
        cut: set[int] = set()
        for user_id, external, entry_id, usage_date, profile, is_unattended in rows:
            block_id = block_of[(user_id, str(external))]
            if usage_date < first_allowed:
                cut.add(block_id)
                continue
            entries_of[block_id].add(entry_id)
            days.append(usage_date)
            if profile:
                profiles[block_id].add(profile)
            if is_unattended:
                unattended[block_id] = True
        all_ids = sorted({eid for ids in entries_of.values() for eid in ids})
        currency = await reporting_currency_for(session, project)
        priced = await AiSpendReportService().entry_spend(
            session,
            user,
            project=project,
            date_from=min(days),
            date_to=max(days),
            entry_ids=all_ids,
            currency=currency,
            include_seat_cost=False,
        )
        out: dict[int, BlockCost] = {}
        for block_id, ids in entries_of.items():
            parts = [priced[eid] for eid in ids if eid in priced]
            if not parts:
                continue
            total = fold_rows(parts, currency, False)
            out[block_id] = BlockCost(
                entries=total.entries,
                tokens=total.total_tokens,
                currency=currency,
                marginal=total.marginal,
                api_equivalent=total.api_equivalent,
                profiles=sorted(profiles[block_id]),
                unattended=unattended[block_id],
                # Which block lost entries to the row bound is unknown: mark every block of the page.
                truncated=cut_all or block_id in cut,
            )
        return out

    # ------------------------------------------------------------------
    # Work activity
    # ------------------------------------------------------------------

    async def activity_for(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        blocks: Sequence[AgentBlock],
        issue_ids: Sequence[int],
    ) -> tuple[dict[int, BlockActivity], dict[reads.ThreadKey, reads.ThreadWork]]:
        """The work activity on *issue_ids* of the blocks' listed members that *user* may read (one query).

        A row counts when its thread is a listed member's (the main thread of a
        listed main row or child session, or a listed subagent's thread) and
        its anchor entry is on one of *issue_ids*, under the rules of the
        session page (``AgentActivityService.visible_clause``, excluded entries
        left out). At most :data:`MAX_ACTIVITY_ROWS` rows, the newest days
        first; when cut, every block of the page is marked ``truncated``.
        Returns the activity per block and the work per member thread.
        """
        main_keys: dict[reads.ClientKey, int] = {}
        thread_keys: dict[reads.ThreadKey, int] = {}
        for block in blocks:
            for member in block.members:
                key = member.thread_key
                if key is None:
                    continue
                thread_keys[key] = block.id
                if member.kind != "subagent":
                    main_keys[(key[0], key[1])] = block.id
        sub_keys = [key for key in thread_keys if key[2] is not None]
        if not thread_keys:
            return {}, {}
        is_sub = and_(AgentWorkActivity.thread_kind == THREAD_SUBAGENT, AgentWorkActivity.thread.is_not(None))
        which: list[ColumnElement[bool]] = []
        if main_keys:
            which.append(
                and_(
                    tuple_(AgentWorkActivity.user_id, AgentWorkActivity.external_session_id).in_(list(main_keys)),
                    not_(is_sub),
                )
            )
        if sub_keys:
            which.append(
                and_(
                    tuple_(
                        AgentWorkActivity.user_id, AgentWorkActivity.external_session_id, AgentWorkActivity.thread
                    ).in_(sub_keys),
                    is_sub,
                )
            )
        rows = (
            await session.execute(
                select(AgentWorkActivity, AiUsageEntry.issue_id)
                .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
                .where(
                    or_(*which),
                    id_in(AiUsageEntry.issue_id, list(issue_ids)),
                    AiUsageEntry.project_id == project.id,
                    AiUsageEntry.excluded_at.is_(None),
                    await AgentActivityService().visible_clause(session, user, project),
                )
                .order_by(AgentWorkActivity.usage_date.desc(), AgentWorkActivity.id.desc())
                .limit(MAX_ACTIVITY_ROWS)
            )
        ).all()
        cut = len(rows) >= MAX_ACTIVITY_ROWS
        by_block: dict[int, list[AgentWorkActivity]] = defaultdict(list)
        by_thread: dict[reads.ThreadKey, list[AgentWorkActivity]] = defaultdict(list)
        for activity, _issue_id in rows:
            thread = activity.thread if activity.thread_kind == THREAD_SUBAGENT and activity.thread else None
            key = (activity.user_id, activity.external_session_id, thread)
            block_id = thread_keys.get(key)
            if block_id is None:  # pragma: no cover - the query names listed threads only
                continue
            by_block[block_id].append(activity)
            by_thread[key].append(activity)
        by_id = {block.id: block for block in blocks}
        out: dict[int, BlockActivity] = {}
        for block_id, items in by_block.items():
            block = by_id[block_id]
            folded = block_activity(items, block.first_at, block.last_at)
            folded.truncated = folded.truncated or cut
            out[block_id] = folded
        work = {key: reads.work_of(items, truncated=cut) for key, items in by_thread.items()}
        return out, work

    async def activity_for_session(
        self,
        session: AsyncSession,
        user: User,
        project: Project,
        agent_session: ClientSession,
        *,
        thread: str | None = None,
    ) -> BlockActivity | None:
        """The work activity of one client session, as :meth:`activity_for` reads it, split by issue.

        *agent_session* is a connection window or an agent sessions read model
        row (``started_at`` and ``last_activity_at`` give the timeline's
        axis). Every activity row whose anchor entry belongs to its client
        session (``belongs_to``: same user and client session id), across the
        project's issues and days, in one query; with *thread*, only that
        subagent thread's rows. ``None`` without any the reader may read. At
        most :data:`MAX_ACTIVITY_ROWS` rows, the newest days first
        (``truncated`` when cut).
        """
        from specivo.services.agent_session_usage import belongs_to

        conditions = [
            belongs_to(agent_session),
            AiUsageEntry.project_id == project.id,
            AiUsageEntry.excluded_at.is_(None),
            await AgentActivityService().visible_clause(session, user, project),
        ]
        if thread is not None:
            conditions += [AgentWorkActivity.thread_kind == "subagent", AgentWorkActivity.thread == thread]
        rows = (
            await session.execute(
                select(AgentWorkActivity, AiUsageEntry.issue_id)
                .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
                .where(*conditions)
                .order_by(AgentWorkActivity.usage_date.desc(), AgentWorkActivity.id.desc())
                .limit(MAX_ACTIVITY_ROWS)
            )
        ).all()
        if not rows:
            return None
        found = [activity for activity, _issue in rows]
        issue_of_entry = {activity.usage_entry_id: issue_id for activity, issue_id in rows}
        activity = block_activity(found, agent_session.started_at, agent_session.last_activity_at)
        activity.truncated = activity.truncated or len(rows) >= MAX_ACTIVITY_ROWS
        activity.issues = issue_split(found, issue_of_entry)
        return activity

    async def session_issue_labels(
        self,
        session: AsyncSession,
        user: User,
        activity: BlockActivity | None,
        measured_issue_ids: Iterable[int | None] = (),
    ) -> dict[int, tuple[str, str]]:
        """:meth:`issue_labels` of the issues of a session's activity split and of *measured_issue_ids*.

        One query, none when no issue is involved.
        """
        keys = {issue_id for issue_id in measured_issue_ids if issue_id is not None}
        if activity is not None:
            keys |= {part.issue_id for part in activity.issues if part.issue_id is not None}
        return await self.issue_labels(session, user, keys) if keys else {}

    async def issue_labels(self, session: AsyncSession, user: User, issue_ids: set[int]) -> dict[int, tuple[str, str]]:
        """``{issue id: (display key, subject)}`` of the issues in *issue_ids* that *user* may see (one query)."""
        if not issue_ids:
            return {}
        stmt = select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.subject).where(Issue.id.in_(issue_ids))
        from specivo.services.issue_service import IssueService

        visibility = await IssueService().visible_issues_clause(session, user)
        if visibility is not None:
            stmt = stmt.where(visibility)
        rows = await session.execute(stmt)
        return {iid: (f"{key}-{number}", subject) for iid, key, number, subject in rows.all()}


__all__ = [
    "BLOCKS_PER_PAGE",
    "MAX_ACTIVITY_ROWS",
    "MEMBERS_SHOWN",
    "STEPS_SHOWN",
    "AgentBlock",
    "AgentPage",
    "AgentTimelineService",
    "BlockCost",
    "BlockCounters",
    "IssueMember",
    "StepRows",
]
