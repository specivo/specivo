"""Folding agent work activity rows into what one session block shows.

Pure functions over :class:`AgentWorkActivity` rows (no database access), so
the Agents tab and the REST read show the same numbers.

A block's rows are one per thread, UTC day and issue segment. The block shows
their totals, one entry per thread (``main`` and each subagent) with the
thread's totals and its numbers per day, and the labelled timeline of every
thread on one axis.

Totals sum counts and seconds. ``files_changed`` is a count of distinct files
only within one row; across rows it is a sum of "file edits by day and
thread" (``files_distinct`` false), unless every row names every file it
counted (``files`` complete, ``files_outside`` zero), in which case it is the
number of distinct paths.

Only what a row's level allows is read from its ``details`` (the ingest
already refuses anything above it): names (MCP servers, commands, files,
subagent type) from ``names`` and ``commits`` rows, commits from ``commits``
rows only. Nothing here formats HTML; templates escape every value.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from specivo.core.agent_activity_ingest import CATEGORIES, LEVEL_COMMITS, LEVEL_NAMES
from specivo.models.agent_work_activity import AgentWorkActivity

#: Timeline segments kept for one block (the longest ones, when there are more).
MAX_SEGMENTS = 500

_NAME_LEVELS = frozenset({LEVEL_NAMES, LEVEL_COMMITS})


@dataclass
class CategoryTotal:
    category: str
    count: int = 0
    seconds: int = 0


@dataclass
class CommandTotal:
    name: str
    count: int = 0
    failed: int = 0


@dataclass
class McpServerTotal:
    server: str
    count: int = 0
    seconds: int = 0


@dataclass
class FileTotal:
    path: str
    edits: int = 0
    added: int = 0
    removed: int = 0


@dataclass
class CommitInfo:
    sha: str
    branch: str | None = None
    subject: str | None = None
    committed_at: datetime | None = None


@dataclass
class Segment:
    start: datetime
    end: datetime
    category: str

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


@dataclass
class ActivityTotals:
    """The summed numbers of some rows (a block, a thread or a thread's day)."""

    rows: int = 0
    categories: list[CategoryTotal] = field(default_factory=list)
    files_changed: int = 0
    #: True when ``files_changed`` counts distinct files, false when it sums edits by day and thread.
    files_distinct: bool = True
    lines_added: int = 0
    lines_removed: int = 0
    test_runs: int = 0
    test_runs_failed: int = 0
    subagents_spawned: int = 0
    commands: list[CommandTotal] = field(default_factory=list)
    mcp_servers: list[McpServerTotal] = field(default_factory=list)
    files: list[FileTotal] = field(default_factory=list)
    files_outside: int = 0
    commits: list[CommitInfo] = field(default_factory=list)
    agent_types: list[str] = field(default_factory=list)

    @property
    def seconds(self) -> int:
        return sum(c.seconds for c in self.categories)

    @property
    def runs(self) -> int:
        return sum(c.count for c in self.categories)


@dataclass
class DayActivity:
    usage_date: date
    totals: ActivityTotals


@dataclass
class ThreadActivity:
    """One thread of a block: the main agent or a subagent, over every day it was reported for."""

    thread: str | None
    thread_kind: str
    totals: ActivityTotals
    days: list[DayActivity]

    @property
    def agent_type(self) -> str | None:
        return self.totals.agent_types[0] if self.totals.agent_types else None


@dataclass
class IssueActivity:
    """The part of a block's activity whose anchor usage entries are on one issue (``None``: on no issue)."""

    issue_id: int | None
    totals: ActivityTotals


@dataclass
class BlockActivity:
    """What a block's reporter said about the work on the agent's machine."""

    totals: ActivityTotals
    threads: list[ThreadActivity]
    timeline: list[Segment]
    #: The axis the timeline is drawn on: the block's own span, widened to the segments.
    axis_start: datetime
    axis_end: datetime
    #: True when rows or timeline spans were left out by a bound, so the numbers may be low.
    truncated: bool = False
    #: Timeline spans left out (the shortest ones) beyond :data:`MAX_SEGMENTS`.
    segments_omitted: int = 0
    #: The totals per issue of the anchor entries, when asked for (``issue_split``); empty otherwise.
    issues: list[IssueActivity] = field(default_factory=list)


def _int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except TypeError, ValueError:
        return 0


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _segments(row: AgentWorkActivity) -> list[Segment]:
    out = []
    for item in row.timeline or []:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        start, end, category = _instant(item[0]), _instant(item[1]), str(item[2])
        if start is None or end is None or not start < end:
            continue
        out.append(Segment(start, end, category if category in CATEGORIES else "other"))
    return out


def _complete_files(row: AgentWorkActivity) -> bool:
    """Whether *row* names every file it counted, so its paths can be counted distinct across rows."""
    if row.files_changed == 0:
        return True
    if row.level not in _NAME_LEVELS:
        return False
    files = (row.details or {}).get("files")
    if not isinstance(files, list):
        return False
    return _int((row.details or {}).get("files_outside")) == 0 and len(files) == row.files_changed


def totals_of(rows: Sequence[AgentWorkActivity]) -> ActivityTotals:
    """The totals of *rows* (see the module docstring)."""
    totals = ActivityTotals(rows=len(rows))
    categories: dict[str, CategoryTotal] = {}
    commands: dict[str, CommandTotal] = {}
    servers: dict[str, McpServerTotal] = {}
    files: dict[str, FileTotal] = {}
    commits: dict[str, CommitInfo] = {}
    agent_types: dict[str, None] = {}
    for row in rows:
        for name, value in (row.categories or {}).items():
            if name not in CATEGORIES or not isinstance(value, dict):
                continue
            total = categories.setdefault(name, CategoryTotal(name))
            total.count += _int(value.get("count"))
            total.seconds += _int(value.get("seconds"))
        totals.files_changed += row.files_changed
        totals.lines_added += row.lines_added
        totals.lines_removed += row.lines_removed
        totals.test_runs += row.test_runs
        totals.test_runs_failed += row.test_runs_failed
        totals.subagents_spawned += row.subagents_spawned
        details = row.details or {}
        if row.level in _NAME_LEVELS:
            for item in details.get("commands") or []:
                command = commands.setdefault(str(item.get("name")), CommandTotal(str(item.get("name"))))
                command.count += _int(item.get("count"))
                command.failed += _int(item.get("failed"))
            for item in details.get("mcp_servers") or []:
                server = servers.setdefault(str(item.get("server")), McpServerTotal(str(item.get("server"))))
                server.count += _int(item.get("count"))
                server.seconds += _int(item.get("seconds"))
            for item in details.get("files") or []:
                path = str(item.get("path"))
                entry = files.setdefault(path, FileTotal(path))
                entry.edits += _int(item.get("edits"))
                entry.added += _int(item.get("added"))
                entry.removed += _int(item.get("removed"))
            totals.files_outside += _int(details.get("files_outside"))
            if isinstance(details.get("agent_type"), str):
                agent_types[details["agent_type"]] = None
        if row.level == LEVEL_COMMITS:
            for item in details.get("commits") or []:
                sha = str(item.get("sha") or "").lower()
                if sha and sha not in commits:
                    commits[sha] = CommitInfo(
                        sha=sha,
                        branch=item.get("branch") or None,
                        subject=item.get("subject") or None,
                        committed_at=_instant(item.get("committed_at")),
                    )
    if len(rows) > 1:
        if all(_complete_files(row) for row in rows):
            totals.files_changed = len(files)
        else:
            totals.files_distinct = False
    totals.categories = [categories[c] for c in CATEGORIES if c in categories]
    totals.commands = sorted(commands.values(), key=lambda c: (-c.count, c.name))
    totals.mcp_servers = sorted(servers.values(), key=lambda s: (-s.count, s.server))
    totals.files = sorted(files.values(), key=lambda f: (-f.edits, f.path))
    totals.commits = sorted(
        commits.values(),
        key=lambda c: (c.committed_at is None, -(c.committed_at.timestamp() if c.committed_at else 0), c.sha),
    )
    totals.agent_types = list(agent_types)
    return totals


def _thread_key(row: AgentWorkActivity) -> tuple[int, str]:
    # The main thread first, then subagents; a row without a thread id is the session's main thread.
    return (0 if row.thread_kind == "main" else 1, row.thread or "")


def block_activity(rows: Iterable[AgentWorkActivity], span_start: datetime, span_end: datetime) -> BlockActivity:
    """Fold a block's rows (each once) into totals, threads and one timeline on the block's axis."""
    unique = list({row.id: row for row in rows}.values())
    by_thread: dict[tuple[int, str], list[AgentWorkActivity]] = defaultdict(list)
    for row in unique:
        by_thread[_thread_key(row)].append(row)
    threads = []
    for key in sorted(by_thread):
        thread_rows = by_thread[key]
        by_day: dict[date, list[AgentWorkActivity]] = defaultdict(list)
        for row in thread_rows:
            by_day[row.usage_date].append(row)
        threads.append(
            ThreadActivity(
                thread=thread_rows[0].thread,
                thread_kind=thread_rows[0].thread_kind,
                totals=totals_of(thread_rows),
                days=[DayActivity(day, totals_of(by_day[day])) for day in sorted(by_day)],
            )
        )
    segments = [segment for row in unique for segment in _segments(row)]
    omitted = max(len(segments) - MAX_SEGMENTS, 0)
    if omitted:
        segments = sorted(segments, key=lambda s: -s.seconds)[:MAX_SEGMENTS]
    segments.sort(key=lambda s: (s.start, s.end))
    axis_start = min([span_start, *(s.start for s in segments)])
    axis_end = max([span_end, *(s.end for s in segments)])
    return BlockActivity(
        totals=totals_of(unique),
        threads=threads,
        timeline=segments,
        axis_start=axis_start,
        axis_end=axis_end,
        segments_omitted=omitted,
    )


def issue_split(rows: Iterable[AgentWorkActivity], issue_of_entry: Mapping[int, int | None]) -> list[IssueActivity]:
    """The totals of *rows* (each once) per issue of their anchor entry, the most time first, no issue last."""
    by_issue: dict[int | None, list[AgentWorkActivity]] = defaultdict(list)
    for row in {row.id: row for row in rows}.values():
        by_issue[issue_of_entry.get(row.usage_entry_id)].append(row)
    parts = [IssueActivity(issue_id, totals_of(issue_rows)) for issue_id, issue_rows in by_issue.items()]
    return sorted(parts, key=lambda p: (p.issue_id is None, -p.totals.seconds, -p.totals.runs, p.issue_id or 0))


@dataclass(frozen=True, slots=True)
class VisibleActivity:
    """The part of a session's activity on issues the reader can see (or on no issue), as measured time counts it.

    The activity rules show a reader their own activity on an issue they
    cannot see (the "An issue you cannot see" row), while measured time never
    counts such an issue. Figures that combine the two (tool time against
    agent time, the reported work's window) use only this part.
    """

    tool_seconds: int = 0
    runs: int = 0
    #: Some activity is on an issue the reader cannot see.
    hidden: bool = False
    truncated: bool = False

    @classmethod
    def of(cls, activity: BlockActivity | None, labels: Mapping[int, object]) -> VisibleActivity | None:
        if activity is None:
            return None
        shown = [p for p in activity.issues if p.issue_id is None or p.issue_id in labels]
        return cls(
            tool_seconds=sum(p.totals.seconds for p in shown),
            runs=sum(p.totals.runs for p in shown),
            hidden=len(shown) < len(activity.issues),
            truncated=activity.truncated,
        )


__all__ = [
    "ActivityTotals",
    "BlockActivity",
    "CategoryTotal",
    "CommandTotal",
    "CommitInfo",
    "DayActivity",
    "FileTotal",
    "IssueActivity",
    "McpServerTotal",
    "Segment",
    "ThreadActivity",
    "VisibleActivity",
    "block_activity",
    "issue_split",
    "totals_of",
]
