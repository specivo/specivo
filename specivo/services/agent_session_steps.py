"""Reading the Specivo steps of an agent session and the thread timelines that assign them.

The database side of ``agent_step_attribution``: which audit rows belong to a
session (the rows of its connection windows; of a window shared by several
client sessions only those within the session's own span), what issues each
row names, and each thread's timeline and issues. The rebuild and the session
page both read through here and assign with the same pure function.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Integer,
    Numeric,
    Text,
    and_,
    cast,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    union,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.agent_work_activity import AgentWorkActivity
from specivo.models.agent_work_session import THREAD_SUBAGENT, AgentWorkSession, AgentWorkSessionIssue
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.agent_step_attribution import (
    STEP_READ_LIMIT,
    STEP_SLACK,
    StepRow,
    ThreadTimeline,
    link_of,
    named_pairs,
    threads_of,
)

# The shapes an audit row names an issue in are those of ``names_issue_clause``: a step counts on a link
# exactly when the reader's hidden-step rule sees the issue it names.
from specivo.services.agent_work_session_reads import _DETAIL_ISSUE_IDS, _DETAIL_STRINGS, _ISSUE_KEY_RE


def named_issues_column() -> Any:
    """A column of ``security_audit_logs``: the existing issues the row names, as ``[[id, project_id], ...]``.

    The shapes of ``agent_work_session_reads.names_issue_clause``: issue-key
    strings anywhere in the details (directly or through
    ``issue_ref_aliases``), ids under the issue id keys, and the row's own
    issue resource. ``NULL`` when it names none.
    """
    strings = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_DETAIL_STRINGS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("named_strings")
    )
    parts = func.regexp_match(
        func.upper(strings.c.value.op("#>>")(literal_column("'{}'::text[]"))), _ISSUE_KEY_RE, type_=ARRAY(Text)
    )
    keys = (
        select(parts[1].label("project_key"), cast(parts[2], Integer).label("number"))
        .select_from(strings)
        .subquery("named_keys")
    )
    by_key = select(Issue.id).join(
        keys, and_(Issue.project_key == keys.c.project_key, Issue.sequence_number == keys.c.number)
    )
    by_alias = select(IssueRefAlias.issue_id).join(
        keys,
        and_(IssueRefAlias.old_project_key == keys.c.project_key, IssueRefAlias.old_sequence_number == keys.c.number),
    )
    numbers = (
        func.jsonb_path_query(SecurityAuditLog.details, cast(literal(_DETAIL_ISSUE_IDS), JSONPATH))
        .table_valued("value")
        .render_derived()
        .alias("named_numbers")
    )
    number = cast(numbers.c.value.op("#>>")(literal_column("'{}'::text[]")), Numeric)
    # Only whole numbers in the id range name an issue (a cast of anything else would fail the query).
    by_id = (
        select(cast(number, Integer))
        .select_from(numbers)
        .where(number == func.trunc(number), number >= 1, number <= 2147483647)
    )
    by_resource = (
        select(SecurityAuditLog.resource_id)
        .where(SecurityAuditLog.resource_type == "issue", SecurityAuditLog.resource_id.is_not(None))
        .correlate(SecurityAuditLog)
    )
    ids: Any = union(by_key, by_alias, by_id, by_resource)
    return (
        select(func.jsonb_agg(func.jsonb_build_array(Issue.id, Issue.project_id)))
        .where(Issue.id.in_(ids))
        .correlate(SecurityAuditLog)
        .scalar_subquery()
    )


@dataclass(frozen=True)
class StepWindows:
    """The connection windows whose audit rows are a session's steps.

    ``own``: every row counts. ``shared``: windows matched to several client
    sessions (one connection, several conversations), whose rows count only
    within ``span`` (the session's own first and last activity, widened by
    the step slack).
    """

    own: tuple[int, ...] = ()
    shared: tuple[int, ...] = ()
    span: tuple[datetime, datetime] | None = None

    @property
    def empty(self) -> bool:
        return not self.own and not (self.shared and self.span)

    @property
    def ids(self) -> tuple[int, ...]:
        return (*self.own, *self.shared)

    def clause(self) -> ColumnElement[bool]:
        """The predicate on ``security_audit_logs`` keeping these windows' rows."""
        parts: list[ColumnElement[bool]] = []
        if self.own:
            parts.append(SecurityAuditLog.agent_session_id.in_(list(self.own)))
        if self.shared and self.span:
            parts.append(
                and_(
                    SecurityAuditLog.agent_session_id.in_(list(self.shared)),
                    SecurityAuditLog.created_at >= self.span[0] - STEP_SLACK,
                    SecurityAuditLog.created_at <= self.span[1] + STEP_SLACK,
                )
            )
        return or_(*parts) if parts else false()


def step_windows(
    windows: Sequence[tuple[int, bool]], started_at: datetime | None, last_activity_at: datetime | None
) -> StepWindows:
    """:class:`StepWindows` from ``(window id, shared)`` pairs and the session's own span."""
    span = (started_at, last_activity_at) if started_at is not None and last_activity_at is not None else None
    return StepWindows(
        own=tuple(sorted(w for w, shared in windows if not shared)),
        shared=tuple(sorted(w for w, shared in windows if shared)),
        span=span,
    )


async def read_step_rows(
    session: AsyncSession,
    windows: StepWindows,
    conditions: Sequence[ColumnElement[bool]] = (),
    limit: int | None = None,
) -> tuple[list[StepRow], int]:
    """The newest *limit* (``STEP_READ_LIMIT``) audit rows of *windows* under *conditions*, and how many in all.

    One query.
    """
    limit = limit or STEP_READ_LIMIT
    if windows.empty:
        return [], 0
    named = named_issues_column().label("named")
    result = await session.execute(
        select(
            SecurityAuditLog.id,
            SecurityAuditLog.created_at,
            named,
            func.count().over().label("total"),
        )
        .where(windows.clause(), *conditions)
        .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
        .limit(limit)
    )
    rows: list[StepRow] = []
    total = 0
    for row_id, created_at, issues, count in result.all():
        total = int(count)
        pairs = named_pairs(issues)
        rows.append(
            StepRow(
                id=int(row_id),
                at=created_at,
                issues=frozenset(issue for issue, _project in pairs),
                link=link_of(pairs),
            )
        )
    return rows, total


async def read_threads(session: AsyncSession, user_id: int, external_session_id: str) -> list[ThreadTimeline]:
    """The threads of client session ``(user_id, external_session_id)``: timelines and worked issues (two queries).

    The rows the rebuild reads: activity rows whose anchor entry is the
    session's own, a subagent's under its thread and every other row under
    the main thread; the issues from the ``worked`` links of the session's rows.
    """
    activity = await session.execute(
        select(AgentWorkActivity.thread, AgentWorkActivity.thread_kind, AgentWorkActivity.timeline)
        .join(AiUsageEntry, AiUsageEntry.id == AgentWorkActivity.usage_entry_id)
        .where(
            AgentWorkActivity.user_id == user_id,
            AgentWorkActivity.external_session_id == external_session_id,
            AiUsageEntry.user_id == user_id,
            AiUsageEntry.external_session_id == external_session_id,
        )
    )
    timelines = [
        (thread if kind == THREAD_SUBAGENT and thread else None, value) for thread, kind, value in activity.all()
    ]
    linked = await session.execute(
        select(AgentWorkSession.thread, AgentWorkSessionIssue.issue_id)
        .join(AgentWorkSessionIssue, AgentWorkSessionIssue.work_session_id == AgentWorkSession.id)
        .where(
            AgentWorkSession.user_id == user_id,
            AgentWorkSession.external_session_id == external_session_id,
            AgentWorkSessionIssue.role == "worked",
            AgentWorkSessionIssue.issue_id.is_not(None),
        )
    )
    issues: dict[str | None, set[int]] = {}
    for thread, issue_id in linked.all():
        if issue_id is not None:
            issues.setdefault(thread, set()).add(int(issue_id))
    return threads_of(timelines, issues)


# ---------------------------------------------------------------------------
# A page of assigned steps (the session page and REST events)
# ---------------------------------------------------------------------------

#: Thread filter values besides a subagent's thread: every step, the main thread's, the unassigned ones.
FILTER_ALL = "all"
FILTER_MAIN = "main"
FILTER_UNASSIGNED = "unassigned"
#: A subagent's filter is its thread behind this prefix, so a thread id can never read as one of the above.
_THREAD_PREFIX = "thread:"


def thread_filter(thread: str) -> str:
    """The filter value of subagent *thread*."""
    return f"{_THREAD_PREFIX}{thread}"


@dataclass(frozen=True)
class ShownStep:
    """One step of a page with the thread it is shown under (``None``: main or unassigned)."""

    row: SecurityAuditLog
    thread: str | None
    #: Assigned to that thread by its time; false: left on the parent (unassigned).
    assigned: bool


@dataclass
class StepsPage:
    """One page of a session's steps, assigned to its threads."""

    steps: list[ShownStep]
    #: Steps matching the thread filter (of the newest ``STEP_READ_LIMIT`` for a filter other than all).
    total: int
    #: Every step of the session's windows under the conditions.
    all_total: int
    #: Steps several threads might have made, left on the parent (of the newest ``STEP_READ_LIMIT``; counted only
    #: with a filter or when the reader sees a subagent).
    contested: int
    #: Some thread reported a timeline, so steps were assigned by time.
    timeline: bool

    #: How many rows were read for the assignment (``STEP_READ_LIMIT``).
    read_limit: int = STEP_READ_LIMIT

    @property
    def truncated(self) -> bool:
        """More steps exist than were read for the assignment."""
        return self.all_total > self.read_limit


def shown_as(assignment: Any, visible: set[str | None]) -> tuple[str | None, bool]:
    """The thread a step is shown under for a reader who may see the threads *visible*, and whether assigned.

    A step assigned to a thread the reader cannot see is shown as unassigned:
    naming that thread would tell of a session the reader may not see.
    """
    if assignment.assigned and assignment.thread in visible:
        return assignment.thread, True
    return None, False


def _keeps(thread_filter: str, shown: tuple[str | None, bool]) -> bool:
    thread, assigned = shown
    if thread_filter == FILTER_ALL:
        return True
    if thread_filter == FILTER_MAIN:
        return assigned and thread is None
    if thread_filter == FILTER_UNASSIGNED:
        return not assigned
    return assigned and thread is not None and thread_filter == f"{_THREAD_PREFIX}{thread}"


async def steps_page(
    session: AsyncSession,
    windows: StepWindows,
    client: tuple[int, str] | None,
    conditions: Sequence[ColumnElement[bool]],
    *,
    visible: set[str | None],
    thread_filter: str = FILTER_ALL,
    offset: int = 0,
    limit: int = 20,
) -> StepsPage:
    """One page of the steps of *windows* under *conditions*, each with the thread it is shown under.

    *client*: the ``(user, client session id)`` whose threads assign the
    steps (``None``: a connection only session, every step unassigned).
    *visible*: the threads the reader may see (``None`` the main thread).
    *thread_filter*: :data:`FILTER_ALL`, :data:`FILTER_MAIN`,
    :data:`FILTER_UNASSIGNED` or :func:`thread_filter`. A fixed number of
    queries: the threads (two), the newest rows for the assignment (with a
    filter, or when the reader sees a subagent, for the contested count; else
    only the count) and the page's rows. *offset* past the end gives an empty page.
    """
    from specivo.services.agent_step_attribution import assign_step, assign_steps, has_timeline

    if windows.empty:
        return StepsPage([], 0, 0, 0, False)
    threads = await read_threads(session, *client) if client is not None else []
    # Every row is assigned only when a filter or the contested note needs it: one step's assignment depends
    # on that step alone, so the page's rows are assigned by themselves otherwise.
    if thread_filter != FILTER_ALL or len(visible) > 1:
        light, all_total = await read_step_rows(session, windows, conditions)
    else:
        light = []
        all_total = int(
            await session.scalar(
                select(func.count()).select_from(SecurityAuditLog).where(windows.clause(), *conditions)
            )
            or 0
        )
    assignments = assign_steps(light, threads)
    contested = sum(1 for a in assignments.values() if a.contested)
    if thread_filter == FILTER_ALL:
        total = all_total
        where: list[ColumnElement[bool]] = [windows.clause(), *conditions]
        page_offset = offset
    else:
        chosen = [row for row in light if _keeps(thread_filter, shown_as(assignments[row.id], visible))]
        total = len(chosen)
        picked = chosen[offset : offset + limit]
        if not picked:
            return StepsPage([], total, all_total, contested, has_timeline(threads))
        where = [
            SecurityAuditLog.id.in_([row.id for row in picked]),
            # Bounds on the partition key, so only the partitions holding the page are read.
            SecurityAuditLog.created_at >= min(row.at for row in picked),
            SecurityAuditLog.created_at <= max(row.at for row in picked),
        ]
        page_offset = 0
    if total <= page_offset:
        return StepsPage([], total, all_total, contested, has_timeline(threads))
    result = await session.execute(
        select(SecurityAuditLog, named_issues_column().label("named"))
        .where(*where)
        .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
        .offset(page_offset)
        .limit(limit)
    )
    steps: list[ShownStep] = []
    for row, issues in result.all():
        pairs = named_pairs(issues)
        step = StepRow(row.id, row.created_at, frozenset(i for i, _p in pairs), link_of(pairs))
        # The same function as the counts, on the same row (also one older than the rows read for them).
        thread, assigned = shown_as(assignments.get(row.id) or assign_step(step, threads), visible)
        steps.append(ShownStep(row, thread, assigned))
    return StepsPage(steps, total, all_total, contested, has_timeline(threads))


@dataclass(frozen=True)
class StepSource:
    """Whose steps a session's timeline lists, and the threads the reader may see.

    ``windows``: :attr:`agent_work_session_reads.SessionScope.step_windows`.
    ``client``: the client session whose threads assign them (``None``: a
    connection only session). ``threads``: each thread the reader may see
    (``None``: the main thread) with its row. ``fixed``: a subagent's own
    thread, the only one its page and events list.
    """

    windows: StepWindows
    client: tuple[int, str] | None
    threads: dict[str | None, AgentWorkSession]
    fixed: str | None = None

    def filter_of(self, value: str | None) -> str:
        """The thread filter *value* names: ``main``, ``unassigned``, a visible subagent's row id, else all."""
        if self.fixed is not None:
            return thread_filter(self.fixed)
        if value in (FILTER_MAIN, FILTER_UNASSIGNED):
            return value
        for thread, row in self.threads.items():
            if thread is not None and value == str(row.id):
                return thread_filter(thread)
        return FILTER_ALL

    def row_of(self, thread: str | None) -> AgentWorkSession:
        """The row a step shown under *thread* belongs to (the main row for the main thread and unassigned)."""
        return self.threads.get(thread) or self.threads[None]


def step_source(scope: Any, children: Sequence[tuple[AgentWorkSession, bool]] = ()) -> StepSource:
    """The :class:`StepSource` of a session (``SessionScope`` *scope*).

    *children*: the main row's direct children and whether each is a stub
    (no visible link of its own); the visible subagents are its threads. A
    subagent's source is fixed to its own thread.
    """
    from specivo.services.agent_work_session_reads import client_key

    main: AgentWorkSession = scope.main
    threads: dict[str | None, AgentWorkSession] = {None: main}
    for child, stub in children:
        if child.thread_kind == THREAD_SUBAGENT and child.thread and not stub:
            threads[child.thread] = child
    row: AgentWorkSession = scope.row
    fixed = None
    if row.thread_kind == THREAD_SUBAGENT and row.thread:
        fixed = row.thread
        threads[row.thread] = row
    return StepSource(scope.step_windows, client_key(main), threads, fixed)


async def session_step_source(session: AsyncSession, project: Any, viewer: Any, row: AgentWorkSession) -> StepSource:
    """:func:`step_source` of *row* for *viewer* in *project*, reading its scope and children."""
    from specivo.services import agent_work_session_reads as reads

    scope = await reads.session_scope(session, project, viewer, row)
    children: list[tuple[AgentWorkSession, bool]] = []
    if row.thread_kind != THREAD_SUBAGENT and scope.shows_own_work:
        kids, _total = await reads.children_of(session, project, viewer, row)
        visible = await reads.links_of(session, scope.link_visible, [k.id for k in kids])
        children = [(k, not visible.get(k.id)) for k in kids]
    return step_source(scope, children)


__all__ = [
    "FILTER_ALL",
    "FILTER_MAIN",
    "FILTER_UNASSIGNED",
    "ShownStep",
    "StepSource",
    "StepWindows",
    "StepsPage",
    "named_issues_column",
    "read_step_rows",
    "read_threads",
    "session_step_source",
    "shown_as",
    "step_source",
    "step_windows",
    "steps_page",
]
