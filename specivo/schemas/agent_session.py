"""Pydantic schemas for AgentSession endpoints."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from specivo.schemas.money import MoneyOut

if TYPE_CHECKING:
    from specivo.services.agent_work_summary import ActivityTotals, BlockActivity


class AgentSessionOut(BaseModel):
    """One agent session: an activity window of an MCP connection, or of a key's plain REST calls."""

    model_config = {"from_attributes": True}

    id: int
    api_key_id: int | None
    user_id: int
    issue_id: int | None
    client_name: str | None
    client_version: str | None
    client_type: str | None
    external_session_id: str | None
    parent_external_session_id: str | None
    parent_session_id: int | None
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    tool_call_count: int = 0
    created_at: datetime
    updated_at: datetime


class AgentSessionDetailOut(AgentSessionOut):
    """An agent session with the number of AI usage entries the caller may read for it, and its work activity."""

    usage_entry_count: int = 0
    work_activity: SessionWorkActivityOut | None = Field(
        None,
        description=(
            "The ai-usage reporter's summary of the work on the agent's machine during this session, over its issues"
            " and days in the project, from activity anchored to usage entries the caller may read; absent when"
            " there is none"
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


class IssueAgentSessionOut(BaseModel):
    """One agent session that worked on an issue: a lineage root with its subagents, counters and cost."""

    id: int = Field(description="The root session's id (its first row when several share a client session id)")
    session_ids: list[int] = Field(description="Every session row of the root (MCP and webhook rows of one run)")
    user_id: int
    user_login: str
    service_account: bool
    client_name: str | None
    client_version: str | None
    client_types: list[str]
    external_session_id: str | None
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    state: Literal["running", "completed", "interrupted", "idle"]
    tool_calls: int = Field(description="Tool calls in the block's audit rows of this project, subagents included")
    approvals_requested: int
    approvals_resolved: dict[str, int] = Field(description="Resolved approvals per choice")
    children: list[int] = Field(description="The subagent sessions' ids, flattened to one level")
    cost: AgentSessionCostOut | None = Field(
        None, description="Absent without view_ai_usage in the project, or when no usage was reported yet"
    )
    work_activity: WorkActivityOut | None = Field(
        None,
        description=(
            "The reporter's summary of the work on the agent's machine, from the activity anchored to usage entries"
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
