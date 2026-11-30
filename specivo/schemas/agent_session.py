"""Pydantic schemas for AgentSession endpoints."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from specivo.schemas.money import MoneyOut
from specivo.schemas.security_audit import AuditLogOut

if TYPE_CHECKING:
    from specivo.services.agent_time_service import SessionAgentTime
    from specivo.services.agent_work_summary import ActivityTotals, BlockActivity


class AgentSessionIssueOut(BaseModel):
    """One visible issue (or the project, without an issue) a session is linked to."""

    issue_id: int | None = Field(description="Null for work in the project without an issue")
    issue_ref: str | None = Field(None, description="The issue's key")
    subject: str | None = None
    role: Literal["worked", "touched"] = Field(
        description="worked: reporter usage, work activity or an issue mark; touched: only Specivo steps name it"
    )
    step_count: int = Field(0, description="Specivo steps of the session on the issue")
    via: list[Literal["usage", "activity", "mark", "steps"]] = Field(
        default_factory=list,
        description=(
            "What links the session to the issue: reporter usage, work activity, an issue mark of its connection,"
            " Specivo steps that name it"
        ),
    )


class AgentSessionTimeOut(BaseModel):
    """The agent time of a session row.

    A main row (or a child client session): the measured time of its client
    session's AI usage in the project that the caller may read. A subagent:
    the sum of the active seconds the reporter measured for its thread when
    every activity record of it carries them (``approximate`` false), else
    the length of its reported active spans (``approximate`` true).
    """

    wall_seconds: int | None = Field(
        None, description="Length of the union of the measured active spans, in seconds; null when approximate"
    )
    active_seconds: int = Field(
        description=(
            "Summed measured active seconds; for a subagent its thread's measured seconds, or (approximate) the"
            " length of its reported active spans"
        )
    )
    measured_entries: int | None = Field(None, description="Entries with measured time; null when approximate")
    unmeasured_entries: int | None = Field(None, description="Entries without measured time; null when approximate")
    approximate: bool = Field(
        False, description="A subagent's time 'about', from its reported spans (its records carry no active_seconds)"
    )


class AgentSessionUsageOut(BaseModel):
    """The AI usage of a session's client session in the project that the caller may read.

    On a subagent (``breakdown`` true): its share of that usage, from the
    tokens by model the reporter sent for its thread, priced with the
    session's entries of the same day and model. A breakdown is never added
    to the session's totals; the subagents and the main thread may add up to
    less than them, never to more.
    """

    entries: int = Field(description="Usage entries counted; 0 on a breakdown")
    spend: list[MoneyOut] = Field(default_factory=list, description="Marginal spend per currency")
    tokens: int | None = Field(None, description="A breakdown's tokens (every class); null on a session's totals")
    api_equivalent: list[MoneyOut] = Field(
        default_factory=list, description="A breakdown's API-equivalent value per currency; empty on a session's totals"
    )
    breakdown: bool = Field(False, description="True on a subagent: its breakdown of the session's usage")


class AgentSessionWorkOut(BaseModel):
    """What the ai-usage reporter said the session did on the agent's machine (a subagent: its thread)."""

    tool_runs: int
    files_changed: int
    test_runs: int
    test_runs_failed: int
    truncated: bool = Field(False, description="Older activity was left out by a bound: the numbers may be low")


class AgentSessionParentOut(BaseModel):
    """The parent session of a session the caller may open."""

    id: int
    label: str | None = Field(
        None, description="Its client (or tool, or client session id); null when it is shown only as an outline"
    )


class AgentSessionOut(BaseModel):
    """An agent session: a client session's main thread, one of its subagents, or a "connection only" one.

    With ``kind=api`` in the list: an API client window (REST key use with no
    agent identity), ``id`` being the window's id.
    """

    id: int
    kind: Literal["main", "subagent", "api"] = Field(
        "main", description="main: a client session (or a connection only); subagent: one of its subagents; api"
    )
    identity: Literal["reporter", "declared", "connection"] | None = Field(
        None,
        description=(
            "How the session is known: reporter data; only a connection that declared its id; only a connection"
            " (connection only). Null for kind=api"
        ),
    )
    user_id: int
    account_login: str | None = None
    tool: str | None = Field(None, description="The AI tool (tool slug) from the reporter data")
    client_name: str | None = None
    client_version: str | None = None
    client_type: str | None = Field(None, description="mcp, rest or webhook: the newest connection's")
    client_kind: Literal["agent", "api"] = "agent"
    external_session_id: str | None = None
    thread: str | None = Field(None, description="A subagent's thread id")
    agent_type: str | None = None
    parent_id: int | None = Field(None, description="The parent session's id; null when hidden from the caller")
    parent_external_session_id: str | None = None
    match: Literal["declared", "marks", "origin"] | None = Field(
        None,
        description=(
            "How the session's connections were tied to it: declared (the client sent its session id), marks (by"
            " issue marks), origin (connection only). Null without a connection, for a subagent or an outline"
        ),
    )
    state: Literal["running", "completed", "idle"] | None = None
    started_at: datetime | None = Field(
        None, description="Null only for a session shown as the parent of visible work with no visible time"
    )
    last_activity_at: datetime | None = None
    ended_at: datetime | None = None
    tool_call_count: int | None = Field(
        0,
        description=(
            "Detail: the steps over the session's connections that the caller sees in this project (the events);"
            " kind=api: the window's calls in this project. Null in the agent session list"
        ),
    )
    step_count: int = Field(0, description="Specivo steps over the issues the caller can see")
    steps_truncated: bool = Field(
        False, description="The connections hold more steps than are counted: the count is of the newest 5,000"
    )
    steps_basis: Literal["thread_time", "connection", "none"] | None = Field(
        None,
        description=(
            "How steps are assigned: thread_time (by the threads' reported timelines), connection (all on the"
            " parent), none (no connection). Null when the caller may not see its steps"
        ),
    )
    issue_id: int | None = Field(None, description="The most recently worked visible issue; use issues")
    issues: list[AgentSessionIssueOut] = Field(default_factory=list)
    agent_time: AgentSessionTimeOut | None = Field(
        None, description="Null without measured time (or reported spans) the caller may read, and for an outline"
    )
    usage: AgentSessionUsageOut | None = Field(
        None,
        description=(
            "Null for an outline or without readable usage; on a subagent its breakdown of the session's usage"
            " (breakdown true), null when the reporter sent none for its thread"
        ),
    )
    work: AgentSessionWorkOut | None = Field(None, description="Null without readable work activity")
    depth: int | None = Field(
        None,
        description=(
            "In a parent's children: 1 directly below it, 2 for a subagent another subagent started, and so on"
            " (a child whose parent the caller does not see is 1); null outside the list's children"
        ),
    )
    child_count: int = Field(0, description="Visible subagents (all rows below a parent)")
    children: list[AgentSessionOut] = Field(default_factory=list, description="At most 50 per parent")
    children_truncated: bool = False
    api_key_id: int | None = Field(None, description="Only in the kind=api list")
    api_key_name: str | None = Field(None, description="The API key's name; only in the kind=api list")


class AgentSessionConnectionOut(BaseModel):
    """A connection window a session ran over."""

    id: int
    client_type: str | None
    client_name: str | None
    client_version: str | None
    match: Literal["declared", "marks", "origin"]
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    tool_call_count: int


class AgentSessionByConnectionOut(BaseModel):
    """The sessions a connection window belongs to that the caller may open, the most recently active first."""

    session_id: int = Field(description="The newest of them (what the web redirect opens)")
    session_ids: list[int]


class SessionAgentTimeIssueOut(BaseModel):
    """The measured agent time of a session's usage on one issue (or on no issue)."""

    issue_id: int | None = Field(description="Null for usage without an issue")
    issue_key: str | None = Field(None, description="The issue's key")
    wall_seconds: int = Field(description="Length of the union of the measured active spans on the issue, in seconds")
    active_seconds: int = Field(description="Summed measured active seconds on the issue")
    measured_entries: int
    unmeasured_entries: int


class SessionAgentTimeOut(AgentSessionTimeOut):
    """Measured agent time of a session's AI usage in the project, from the entries the caller may read.

    The rules of ``GET /api/v1/issues/{ref}/agent-time/``: entries of issues
    the caller cannot see never count; entries without an issue do. For a
    session that worked on one issue only, the numbers equal that issue's
    (without sub-issues). ``wall_seconds`` of the issues are never added up:
    a union is not additive. ``tool_seconds`` is the time inside tool runs the
    reporter sent (``work_activity.totals.seconds``), without the model's
    thinking and writing. A subagent's detail has only its time "about"
    (``approximate``, ``active_seconds``).
    """

    tool_seconds: int | None = Field(None, description="Seconds inside tool runs, from work_activity; null without it")
    versions: list[int] = Field(default_factory=list, description="Active-time definition versions present, ascending")
    partial_view: bool = Field(
        False, description="True when the caller does not see every counted entry of the session"
    )
    first_active_at: datetime | None = Field(None, description="Start of the earliest measured span")
    last_active_at: datetime | None = Field(None, description="End of the latest measured span")
    issues: list[SessionAgentTimeIssueOut] = Field(
        default_factory=list, description="The measured time per issue, the longest wall clock first, no issue last"
    )


class AgentSessionDetailOut(AgentSessionOut):
    """An agent session with its connections, active days, parent, children, agent time and work activity.

    For a subagent, ``connections`` are its parent session's. ``children`` are
    the direct children (subagents and child client sessions) the caller may
    see, at most 500 (``child_count`` is the whole number).
    """

    connections: list[AgentSessionConnectionOut] = Field(default_factory=list)
    days: list[date] = Field(
        default_factory=list,
        description="UTC days with visible activity (usage, work activity, steps; a subagent: its thread's work)",
    )
    parent: AgentSessionParentOut | None = Field(None, description="Null without a parent or when hidden")
    usage_entry_count: int = Field(
        0, description="Every AI usage entry of the session in the project, excluded ones too"
    )
    agent_time: SessionAgentTimeOut | None = Field(
        None,
        description=(
            "Measured agent time of the session's AI usage in the project that the caller may read; absent when no"
            " such entry has measured time. A subagent: its time 'about' (approximate)"
        ),
    )
    work_activity: SessionWorkActivityOut | None = Field(
        None,
        description=(
            "The ai-usage reporter's summary of the work on the agent's machine during this session (for a subagent,"
            " its thread only), over its issues and days in the project, from activity anchored to usage entries the"
            " caller may read; absent when there is none"
        ),
    )


class AgentSessionCostOut(BaseModel):
    """The AI usage of an issue's agent session block that the caller may read, in the reporting currency.

    ``spend`` is the marginal spend and ``api_equivalent`` the API-equivalent
    value of the entries, without seat cost; amounts without an exchange rate
    are left out of both.
    """

    entries: int
    tokens: int
    currency: str
    spend: MoneyOut | None = None
    api_equivalent: MoneyOut | None = None
    profiles: list[str] = Field(default_factory=list)
    unattended: bool = False
    truncated: bool = Field(False, description="Some entries were left out by a bound: the sums are low")


class WorkActivityCategoryOut(BaseModel):
    category: Literal["read", "search", "edit", "shell", "test", "git", "web", "subagent", "mcp", "other"]
    count: int
    seconds: int


class WorkActivityCommandOut(BaseModel):
    name: str = Field(description="A program's base name, for git with its verb; never arguments")
    count: int
    failed: int


class WorkActivityMcpServerOut(BaseModel):
    server: str
    count: int
    seconds: int


class WorkActivityFileOut(BaseModel):
    path: str = Field(description="Repository-relative path, as reported")
    edits: int
    added: int
    removed: int


class WorkActivityCommitOut(BaseModel):
    sha: str
    branch: str | None = None
    subject: str | None = None
    committed_at: datetime | None = None


class WorkActivityTotalsOut(BaseModel):
    """Summed work activity of some reported rows (a block, a thread or one of its days).

    ``files_changed`` counts distinct files when ``files_distinct`` is true;
    otherwise it sums the files edited per day and thread. ``commands``,
    ``mcp_servers``, ``files``, ``files_outside`` and ``agent_types`` are
    filled only from rows reported at level ``names`` or ``commits``,
    ``commits`` only from rows at level ``commits``.
    """

    rows: int
    runs: int = Field(description="Tool runs over every category")
    seconds: int = Field(description="Seconds of tool runs over every category")
    categories: list[WorkActivityCategoryOut]
    files_changed: int
    files_distinct: bool
    lines_added: int
    lines_removed: int
    test_runs: int
    test_runs_failed: int
    subagents_spawned: int
    commands: list[WorkActivityCommandOut] = Field(default_factory=list)
    mcp_servers: list[WorkActivityMcpServerOut] = Field(default_factory=list)
    files: list[WorkActivityFileOut] = Field(default_factory=list)
    files_outside: int = 0
    commits: list[WorkActivityCommitOut] = Field(default_factory=list)
    agent_types: list[str] = Field(default_factory=list)


class WorkActivityDayOut(BaseModel):
    usage_date: date
    totals: WorkActivityTotalsOut


class WorkActivityThreadOut(BaseModel):
    thread: str | None = Field(description="The reporter's opaque thread id (a hash), or null for the main thread")
    thread_kind: Literal["main", "subagent"]
    agent_type: str | None = None
    totals: WorkActivityTotalsOut
    days: list[WorkActivityDayOut]


class WorkActivitySegmentOut(BaseModel):
    start: datetime
    end: datetime
    category: str


class WorkActivityIssueOut(BaseModel):
    """The part of a session's work activity whose anchor usage entries are on one issue."""

    issue_id: int | None = Field(description="Null for activity on no issue, or on an issue the caller cannot see")
    issue_key: str | None = Field(None, description="The issue's key, when the caller may see the issue")
    hidden: bool = Field(False, description="True for the caller's own activity on an issue they cannot see")
    totals: WorkActivityTotalsOut


class WorkActivityOut(BaseModel):
    """What the ai-usage reporter said the agent did on its own machine, for one block or one session.

    A second source next to the audit steps, never merged with them: a
    summary a client reported, not events the server witnessed.
    """

    source: Literal["ai-usage-reporter"] = "ai-usage-reporter"
    totals: WorkActivityTotalsOut
    threads: list[WorkActivityThreadOut]
    timeline: list[WorkActivitySegmentOut]
    truncated: bool = Field(
        False, description="Rows of the page were left out by a bound (oldest days first): the numbers may be low"
    )
    segments_omitted: int = Field(0, description="Shortest timeline spans left out beyond the 500 kept")


class SessionWorkActivityOut(WorkActivityOut):
    """The work activity of one session, with its totals split by issue."""

    issues: list[WorkActivityIssueOut] = Field(
        default_factory=list, description="The totals per issue of the anchor usage entries, the most time first"
    )


class IssueAgentMemberOut(BaseModel):
    """A member of an issue's agent session block that worked on the issue (role ``worked``)."""

    id: int = Field(description="The member's agent session id (its page: /projects/{key}/agent-sessions/{id}/)")
    kind: Literal["main", "subagent", "session"] = Field(
        description="main: the block's root; subagent: a subagent thread; session: a child client session"
    )
    agent_type: str | None = None
    thread: str | None = None
    state: Literal["running", "completed", "idle"]
    first_at: datetime = Field(description="First evidence of its work on the issue")
    last_at: datetime = Field(description="Last evidence of its work on the issue")
    step_count: int = Field(description="Specivo steps assigned to it on the issue")
    wall_seconds: int | None = Field(
        None, description="Measured wall clock of its client session on the issue (main and session members)"
    )
    active_seconds: int | None = Field(None, description="Measured agent time of its client session on the issue")
    about_seconds: int | None = Field(
        None,
        description=(
            "A subagent's reported active spans on the issue, in seconds (its time 'about'); null when thread_seconds"
            " is set"
        ),
    )
    thread_seconds: int | None = Field(
        None,
        description="A subagent's measured active seconds on the issue, when every record of its thread carries them",
    )
    tool_runs: int | None = Field(None, description="Tool runs on the issue, from the reporter's work activity")
    files_changed: int | None = None
    test_runs: int | None = None
    test_runs_failed: int | None = None


class IssueAgentSessionOut(BaseModel):
    """One agent session tree that worked on an issue: its root, its members on the issue, counters and cost.

    The visibility rules are those of the session page: a root the caller sees only for its members
    (``stub``) returns none of its own fields.
    """

    id: int = Field(description="The block's session id: the tree's root (same as session_id)")
    session_id: int = Field(description="The tree's root session id (its page: /projects/{key}/agent-sessions/{id}/)")
    stub: bool = Field(False, description="The root is shown only for its members: none of its own fields are set")
    session_ids: list[int] = Field(description="The connection windows whose steps the block counts")
    user_id: int
    user_login: str
    service_account: bool
    client_name: str | None
    client_version: str | None
    client_types: list[str]
    external_session_id: str | None
    started_at: datetime = Field(description="First work of the members on the issue")
    last_activity_at: datetime = Field(description="Last work of the members on the issue")
    ended_at: datetime | None
    state: Literal["running", "completed", "interrupted", "idle"]
    tool_calls: int = Field(
        description="Tool calls in the block's steps of this project that name the issue (or a visible sub-issue)"
        " or no issue"
    )
    approvals_requested: int
    approvals_resolved: dict[str, int] = Field(description="Resolved approvals per choice")
    children: list[int] = Field(description="The ids of the members other than the root (subagents, child sessions)")
    members: list[IssueAgentMemberOut] = Field(
        default_factory=list, description="The members that worked on the issue (at most 50), the root first"
    )
    members_total: int = Field(0, description="Members that worked on the issue, also those beyond the listed ones")
    other_members: int = Field(
        0, description="Other members of the tree the caller may see on the session page (not on this issue)"
    )
    cost_scope: Literal["issue"] = Field(
        "issue", description="cost is the usage on this issue (and visible sub-issues with sub), not the session's"
    )
    cost: AgentSessionCostOut | None = Field(
        None, description="Absent without view_ai_usage in the project, or when no usage was reported yet"
    )
    work_activity: WorkActivityOut | None = Field(
        None,
        description=(
            "The reporter's summary of the members' work on the issue, from the activity anchored to usage entries"
            " the caller may read; absent when there is none"
        ),
    )


def _work_totals_out(totals: ActivityTotals) -> WorkActivityTotalsOut:
    return WorkActivityTotalsOut(
        rows=totals.rows,
        runs=totals.runs,
        seconds=totals.seconds,
        categories=[
            WorkActivityCategoryOut(category=c.category, count=c.count, seconds=c.seconds) for c in totals.categories
        ],
        files_changed=totals.files_changed,
        files_distinct=totals.files_distinct,
        lines_added=totals.lines_added,
        lines_removed=totals.lines_removed,
        test_runs=totals.test_runs,
        test_runs_failed=totals.test_runs_failed,
        subagents_spawned=totals.subagents_spawned,
        commands=[WorkActivityCommandOut(name=c.name, count=c.count, failed=c.failed) for c in totals.commands],
        mcp_servers=[
            WorkActivityMcpServerOut(server=m.server, count=m.count, seconds=m.seconds) for m in totals.mcp_servers
        ],
        files=[WorkActivityFileOut(path=f.path, edits=f.edits, added=f.added, removed=f.removed) for f in totals.files],
        files_outside=totals.files_outside,
        commits=[
            WorkActivityCommitOut(sha=c.sha, branch=c.branch, subject=c.subject, committed_at=c.committed_at)
            for c in totals.commits
        ],
        agent_types=totals.agent_types,
    )


def work_activity_out(activity: BlockActivity | None) -> WorkActivityOut | None:
    """A block's work activity as REST returns it: the numbers the Agents tab shows."""
    if activity is None:
        return None
    return WorkActivityOut(
        totals=_work_totals_out(activity.totals),
        threads=[
            WorkActivityThreadOut(
                thread=t.thread,
                thread_kind=t.thread_kind,
                agent_type=t.agent_type,
                totals=_work_totals_out(t.totals),
                days=[WorkActivityDayOut(usage_date=d.usage_date, totals=_work_totals_out(d.totals)) for d in t.days],
            )
            for t in activity.threads
        ],
        timeline=[WorkActivitySegmentOut(start=s.start, end=s.end, category=s.category) for s in activity.timeline],
        truncated=activity.truncated,
        segments_omitted=activity.segments_omitted,
    )


def session_work_activity_out(
    activity: BlockActivity | None, issue_keys: Mapping[int, str]
) -> SessionWorkActivityOut | None:
    """One session's work activity as REST returns it: the numbers of the session page, split by issue.

    *issue_keys* (``{issue id: display key}`` of the issues the caller may
    see) labels ``activity.issues``; a part on an issue missing from it is
    returned without its id, marked ``hidden``.
    """
    base = work_activity_out(activity)
    if activity is None or base is None:
        return None
    issues = []
    for part in activity.issues:
        key = issue_keys.get(part.issue_id) if part.issue_id is not None else None
        issues.append(
            WorkActivityIssueOut(
                issue_id=part.issue_id if key is not None else None,
                issue_key=key,
                hidden=part.issue_id is not None and key is None,
                totals=_work_totals_out(part.totals),
            )
        )
    return SessionWorkActivityOut(**dict(base), issues=issues)


def session_agent_time_out(
    agent_time: SessionAgentTime, issue_keys: Mapping[int, str], tool_seconds: int | None
) -> SessionAgentTimeOut | None:
    """One session's measured agent time as REST returns it; ``None`` when nothing measured is visible.

    *issue_keys* (``{issue id: display key}``) labels the issues; every issue
    in ``agent_time.by_issue`` is one the caller may see.
    """
    if not agent_time.measured:
        return None
    total = agent_time.total
    parts = sorted(agent_time.by_issue.items(), key=lambda item: (item[0] is None, -item[1].wall_seconds, item[0] or 0))
    return SessionAgentTimeOut(
        wall_seconds=total.wall_seconds,
        active_seconds=total.active_seconds,
        tool_seconds=tool_seconds,
        measured_entries=total.measured_entries,
        unmeasured_entries=total.unmeasured_entries,
        versions=list(total.versions),
        partial_view=agent_time.partial_view,
        first_active_at=agent_time.first_active_at,
        last_active_at=agent_time.last_active_at,
        issues=[
            SessionAgentTimeIssueOut(
                issue_id=issue_id,
                issue_key=issue_keys.get(issue_id) if issue_id is not None else None,
                wall_seconds=t.wall_seconds,
                active_seconds=t.active_seconds,
                measured_entries=t.measured_entries,
                unmeasured_entries=t.unmeasured_entries,
            )
            for issue_id, t in parts
        ],
    )


class AgentSessionEventOut(AuditLogOut):
    """One Specivo step of an agent session (an audit row of its connections), with the thread it went to.

    Subagents share their parent's connection, so the row does not say which
    thread made the call. ``assigned_by`` ``thread_time``: exactly one thread's
    reported timeline covered its time (or one of several worked on the issue
    it names), and ``assigned_to`` is that thread's session. ``connection``:
    no thread could be told, and it stays on the parent (``assigned_to`` the
    main session).
    """

    assigned_to: int | None = Field(None, description="Agent session id the step is assigned to")
    assigned_by: Literal["thread_time", "connection"] = Field(
        "connection", description="thread_time: by the thread's timeline; connection: left on the parent"
    )
