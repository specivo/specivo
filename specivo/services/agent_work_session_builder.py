"""What one client session's rows and links in the agent sessions read model should be.

Pure functions over the rows read from the sources (no database access), so
the rebuild (``AgentWorkSessionService.rebuild``) only compares and writes.

One client session is ``(user_id, external_session_id)``. Its sources:

- usage entries with that session id (excluded ones too: exclusion is a
  report matter, the session still worked there);
- work activity rows with that session id, one per thread, day and issue
  segment, each anchored to one of those entries;
- the connection windows linked to it: those that declare the id, and those
  matched to it by issue marks (:func:`match_windows`); and the marks of
  those windows.

The plan is one main row (``thread`` ``None``) and one row per subagent
thread, and the links of each row:

- a thread's activity rows link it to their anchor entries' issue
  (``via_activity``);
- usage entries on an issue (or on a project without an issue) that no
  thread's activity covers link the main row (``via_usage``);
- the windows' marks link the subagent thread active at the mark, else the
  main row (``via_mark``).

A window without a client session id is matched to client sessions by its
issue marks (:func:`match_windows`). A mark ``(issue K, time t)`` matches a
client session of the same account that worked on K around t: a usage entry
of it on K that the reporter attributed from the agent's own marking calls
(``agent_log``) whose span, widened by :data:`MARK_MATCH_SLACK_SECONDS`,
contains t, or a work activity row of it anchored on K with a timeline
segment within that slack of t. Sessions of one session tree (a parent and
the children it spawned, :class:`SessionTree`) that explain one mark at once
resolve to their lowest common ancestor; sessions of two trees block it.
Matching is read side only: it decides what is shown together, never where
usage is booked.

A cleared activity record (no timeline, every count zero) names no work: a
thread whose every record is cleared gets no row.

Specivo steps (the audit rows of the session's windows) are assigned to its
threads by :func:`apply_steps` (``agent_step_attribution``): each row's and
link's ``step_count``, a link only steps name (role ``touched``), and the
rows' ``steps_basis``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from specivo.core.agent_activity_ingest import LEVEL_COMMITS, LEVEL_NAMES
from specivo.models.agent_work_activity import COUNTER_COLUMNS
from specivo.models.agent_work_session import (
    IDENTITY_DECLARED,
    IDENTITY_REPORTER,
    THREAD_MAIN,
    THREAD_SUBAGENT,
)
from specivo.services.agent_step_attribution import (
    BASIS_CONNECTION,
    BASIS_THREAD_TIME,
    StepCounts,
    StepRow,
    ThreadTimeline,
    assign_steps,
    count_steps,
    has_timeline,
    threads_of,
)

_NAME_LEVELS = frozenset({LEVEL_NAMES, LEVEL_COMMITS})

#: How far (seconds) a mark may lie outside the reporter's span of the same issue and still match it.
#: The reporter builds its issue segments from the same marking calls, read from the agent's transcript,
#: so a mark and its segment start within seconds of each other; the slack absorbs clock skew and the
#: second precision of the reporter's times without reaching the next task of a busy agent. Also the
#: margin within which a subagent thread counts as active at a mark.
MARK_MATCH_SLACK_SECONDS = 120
MARK_MATCH_SLACK = timedelta(seconds=MARK_MATCH_SLACK_SECONDS)


@dataclass(frozen=True)
class EntrySource:
    """The fields of one usage entry the plan reads."""

    id: int
    project_id: int | None
    issue_id: int | None
    started_at: datetime | None
    ended_at: datetime | None
    created_at: datetime
    parent_session_id: str | None
    tool_slug: str
    #: The entry's UTC day; only the retention check of a rebuild reads it.
    usage_date: date | None = None

    @property
    def first(self) -> datetime:
        return self.started_at or self.ended_at or self.created_at

    @property
    def last(self) -> datetime:
        return self.ended_at or self.started_at or self.created_at


@dataclass(frozen=True)
class ActivitySource:
    """The fields of one work activity row the plan reads (timeline bounds only, not the segments)."""

    usage_entry_id: int
    thread: str | None
    thread_kind: str
    level: str
    usage_date: date
    updated_at: datetime
    tool_slug: str
    first: datetime | None
    last: datetime | None
    segments: int
    counters: tuple[int, ...]
    categories: Mapping[str, Any]
    agent_type: str | None
    #: The row's timeline segments as stored (JSON), for assigning steps; empty when not read.
    timeline: Sequence[Any] = ()
    #: The thread that started this one (optional record field), as the reporter sent it.
    parent_thread: str | None = None

    @property
    def thread_key(self) -> str | None:
        """The row this activity belongs to: a subagent's thread, or ``None`` for the main thread."""
        return self.thread if self.thread_kind == THREAD_SUBAGENT and self.thread else None

    @property
    def cleared(self) -> bool:
        """A record that names no work: no timeline segment, every count and category zero."""
        if self.segments or any(self.counters):
            return False
        for value in self.categories.values():
            if isinstance(value, Mapping) and (_int(value.get("count")) or _int(value.get("seconds"))):
                return False
        return True


@dataclass(frozen=True)
class WindowSource:
    """One connection window linked to the client session."""

    id: int
    declared: bool
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    client_name: str | None
    client_version: str | None
    parent_external_session_id: str | None
    #: Matched by marks to several client sessions (one connection, several conversations): its own times
    #: and client say nothing about this session, only the marks that matched it do.
    shared: bool = False


@dataclass(frozen=True)
class MarkSource:
    agent_session_id: int
    project_id: int
    issue_id: int
    first_marked_at: datetime
    last_marked_at: datetime


@dataclass
class RowPlan:
    """The wanted fields of one row (main or subagent)."""

    thread: str | None
    thread_kind: str
    identity: str
    started_at: datetime
    last_activity_at: datetime
    ended_at: datetime | None
    tool_slug: str | None
    client_name: str | None
    client_version: str | None
    agent_type: str | None
    parent_external_session_id: str | None = None
    #: A subagent's parent thread: another subagent of the plan (``nest_subagents``), ``None`` for the main thread.
    parent_thread: str | None = None
    step_count: int = 0
    steps_basis: str = BASIS_CONNECTION
    steps_truncated: bool = False


@dataclass
class LinkPlan:
    via_usage: bool = False
    via_activity: bool = False
    via_mark: bool = False
    first_at: datetime | None = None
    last_at: datetime | None = None
    step_count: int = 0

    @property
    def worked(self) -> bool:
        return self.via_usage or self.via_activity or self.via_mark

    def widen(self, first: datetime, last: datetime) -> None:
        self.first_at = first if self.first_at is None else min(self.first_at, first)
        self.last_at = last if self.last_at is None else max(self.last_at, last)


#: A link's key: the row's thread (``None`` for the main row), the project and the issue (``None``: no issue).
LinkKey = tuple[str | None, int, int | None]


@dataclass
class SessionPlan:
    main: RowPlan
    subagents: dict[str, RowPlan] = field(default_factory=dict)
    links: dict[LinkKey, LinkPlan] = field(default_factory=dict)
    #: The windows that declare the client session id (``declared`` connections of the main row).
    declared_windows: frozenset[int] = frozenset()
    #: Each thread's timeline and worked issues, which assign the steps (``apply_steps``).
    threads: list[ThreadTimeline] = field(default_factory=list)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except TypeError, ValueError:
        return 0


def _span(instants: Iterable[datetime | None]) -> tuple[datetime, datetime] | None:
    found = [moment for moment in instants if moment is not None]
    if not found:
        return None
    return min(found), max(found)


def plan_client_session(
    external_session_id: str,
    entries: Sequence[EntrySource],
    activities: Sequence[ActivitySource],
    windows: Sequence[WindowSource],
    marks: Sequence[MarkSource],
) -> SessionPlan | None:
    """The rows and links of one client session from its sources; ``None`` when no source names it.

    *windows* are the windows that declare the id and those matched to it by
    marks, *marks* theirs (for a window matched to several client sessions,
    only the marks that matched this one: :func:`marks_for`). A session
    known only from matched windows exists too.
    """
    declared = [w for w in windows if w.declared]
    if not entries and not windows:
        return None
    by_id = {entry.id: entry for entry in entries}
    # A cleared record names no work, and one whose anchor is not among the entries cannot be placed.
    working = [_Placed(a, by_id[a.usage_entry_id]) for a in activities if not a.cleared and a.usage_entry_id in by_id]
    main = _main_row(external_session_id, entries, working, windows, marks)
    plan = SessionPlan(main=main, declared_windows=frozenset(w.id for w in declared))
    plan.subagents = _subagent_rows(main, working)
    plan.links = _links(entries, working, marks)
    worked: dict[str | None, set[int]] = {}
    for (thread, _project, issue_id), link in plan.links.items():
        if issue_id is not None and link.worked:
            worked.setdefault(thread, set()).add(issue_id)
    plan.threads = threads_of(
        [(p.thread_key, p.activity.timeline) for p in working], worked, threads=[None, *plan.subagents]
    )
    basis = BASIS_THREAD_TIME if has_timeline(plan.threads) else BASIS_CONNECTION
    for row in (main, *plan.subagents.values()):
        row.steps_basis = basis
    return plan


def apply_steps(plan: SessionPlan, rows: Sequence[StepRow]) -> StepCounts:
    """Assign the steps *rows* to the plan's threads and count them on its rows and links.

    Each row's ``step_count`` is the steps assigned to it; each link's the
    steps of that row that count on it (``StepRow.link``), widening the link's
    first and last time. A link only steps name is added without a flag (role
    ``touched``). Returns the counts.
    """
    counts = count_steps(rows, assign_steps(rows, plan.threads))
    plan.main.step_count = counts.by_thread.get(None, 0)
    for thread, row in plan.subagents.items():
        row.step_count = counts.by_thread.get(thread, 0)
    for key, tally in counts.by_link.items():
        if tally.first_at is None or tally.last_at is None:  # pragma: no cover - a tally has steps
            continue
        link = plan.links.setdefault(key, LinkPlan())
        link.step_count = tally.count
        link.widen(tally.first_at, tally.last_at)
    return counts


@dataclass(frozen=True)
class _Placed:
    """A working activity row with its anchor entry, and the span it covers."""

    activity: ActivitySource
    anchor: EntrySource

    @property
    def thread_key(self) -> str | None:
        return self.activity.thread_key

    @property
    def first(self) -> datetime:
        return self.activity.first or self.anchor.first

    @property
    def last(self) -> datetime:
        return self.activity.last or self.anchor.last


def _newest_first[T](items: Iterable[T], key: Any) -> list[T]:
    return sorted(items, key=key, reverse=True)


def _main_row(
    external_session_id: str,
    entries: Sequence[EntrySource],
    working: Sequence[_Placed],
    windows: Sequence[WindowSource],
    marks: Sequence[MarkSource],
) -> RowPlan:
    span = _span(
        [
            *(moment for e in entries for moment in (e.first, e.last)),
            *(moment for p in working if p.thread_key is None for moment in (p.first, p.last)),
            *(moment for w in windows if not w.shared for moment in (w.started_at, w.last_activity_at)),
            *(moment for m in marks for moment in (m.first_marked_at, m.last_marked_at)),
        ]
    )
    if span is None:  # pragma: no cover - the caller checked that entries or declaring windows exist
        raise ValueError("A client session without sources has no main row")
    own = [w for w in windows if not w.shared]
    by_window = _newest_first(own, lambda w: (w.last_activity_at, w.id))
    client = next((w for w in by_window if w.client_name), None)
    # Ended when every window ended (a session known only from the reporter has no end). A shared window
    # lives on for the next conversation: it says nothing about this one's end.
    ended = [w.ended_at for w in own]
    ended_at = max(e for e in ended if e is not None) if ended and None not in ended else None
    # Activity is placed only on entries, so a session without entries has no working activity either.
    tool_slug = main_tool(entries)
    parent = parent_ref(external_session_id, entries, windows)
    return RowPlan(
        thread=None,
        thread_kind=THREAD_MAIN,
        # A matched window is matched by reporter data: only declaring windows alone make a declared row.
        identity=IDENTITY_DECLARED if not entries and all(w.declared for w in windows) else IDENTITY_REPORTER,
        started_at=span[0],
        last_activity_at=span[1],
        ended_at=ended_at,
        tool_slug=tool_slug,
        client_name=client.client_name if client is not None else None,
        client_version=client.client_version if client is not None else None,
        agent_type=None,
        parent_external_session_id=parent,
    )


def parent_ref(external_session_id: str, entries: Sequence[EntrySource], windows: Sequence[WindowSource]) -> str | None:
    """The parent client session the sources of *external_session_id* name (the main row's).

    The newest declaring window's declaration wins, then the newest entry
    naming one. Matched windows declare nothing, so the answer is known
    before matching.
    """
    declared = _newest_first((w for w in windows if w.declared), lambda w: (w.last_activity_at, w.id))
    parents = [w.parent_external_session_id for w in declared]
    parents += [e.parent_session_id for e in _newest_first(entries, lambda e: (e.last, e.id))]
    return next((p for p in parents if p and p != external_session_id), None)


def main_tool(entries: Sequence[EntrySource]) -> str | None:
    """The AI tool of a client session's main row: the newest entry's."""
    newest = _newest_first(entries, lambda e: (e.last, e.id))
    return newest[0].tool_slug if newest else None


def _subagent_rows(main: RowPlan, working: Sequence[_Placed]) -> dict[str, RowPlan]:
    threads: dict[str, list[_Placed]] = {}
    for placed in working:
        if placed.thread_key is not None:
            threads.setdefault(placed.thread_key, []).append(placed)
    rows: dict[str, RowPlan] = {}
    for thread, group in threads.items():
        typed = [p.activity for p in group if p.activity.level in _NAME_LEVELS and p.activity.agent_type]
        newest = max(typed, key=lambda a: (a.usage_date, a.updated_at), default=None)
        # The newest record decides, also when it leaves the parent out (the main thread started it).
        parent = max((p.activity for p in group), key=lambda a: (a.usage_date, a.updated_at), default=None)
        rows[thread] = RowPlan(
            thread=thread,
            thread_kind=THREAD_SUBAGENT,
            identity=IDENTITY_REPORTER,
            started_at=min(p.first for p in group),
            last_activity_at=max(p.last for p in group),
            ended_at=main.ended_at,
            tool_slug=max(group, key=lambda p: (p.activity.usage_date, p.activity.updated_at)).activity.tool_slug,
            client_name=main.client_name,
            client_version=main.client_version,
            agent_type=newest.agent_type if newest is not None else None,
            parent_thread=parent.parent_thread if parent is not None else None,
        )
    nest_subagents(rows)
    return rows


def nest_subagents(rows: Mapping[str, RowPlan]) -> None:
    """Keep each subagent's ``parent_thread`` only where it names another subagent of *rows* without a cycle.

    A parent thread that is unknown (not a subagent of this client session),
    the thread itself, or part of a cycle falls back to ``None``: the main
    row. Threads below a cycle keep their parent, which now hangs under the
    main row.
    """
    for row in rows.values():
        if row.parent_thread is not None and (row.parent_thread == row.thread or row.parent_thread not in rows):
            row.parent_thread = None
    done: set[str] = set()
    for start in rows:
        path: list[str] = []
        thread: str | None = start
        while thread is not None and thread not in done and thread not in path:
            path.append(thread)
            thread = rows[thread].parent_thread
        if thread is not None and thread in path:
            for member in path[path.index(thread) :]:
                rows[member].parent_thread = None
        done.update(path)


def _links(
    entries: Sequence[EntrySource], working: Sequence[_Placed], marks: Sequence[MarkSource]
) -> dict[LinkKey, LinkPlan]:
    links: dict[LinkKey, LinkPlan] = {}
    covered: set[tuple[int, int | None]] = set()
    for placed in working:
        anchor = placed.anchor
        if anchor.project_id is None:
            continue
        covered.add((anchor.project_id, anchor.issue_id))
        link = links.setdefault((placed.thread_key, anchor.project_id, anchor.issue_id), LinkPlan())
        link.via_activity = True
        link.widen(placed.first, placed.last)
    for entry in entries:
        if entry.project_id is None or (entry.project_id, entry.issue_id) in covered:
            continue
        link = links.setdefault((None, entry.project_id, entry.issue_id), LinkPlan())
        link.via_usage = True
        link.widen(entry.first, entry.last)
    subagents = [p for p in working if p.thread_key is not None]
    for mark in marks:
        first = _thread_at(subagents, mark.issue_id, mark.first_marked_at)
        last = _thread_at(subagents, mark.issue_id, mark.last_marked_at)
        if first == last:
            spans = [(first, mark.first_marked_at, mark.last_marked_at)]
        else:
            spans = [
                (first, mark.first_marked_at, mark.first_marked_at),
                (last, mark.last_marked_at, mark.last_marked_at),
            ]
        for thread, start, end in spans:
            link = links.setdefault((thread, mark.project_id, mark.issue_id), LinkPlan())
            link.via_mark = True
            link.widen(start, end)
    return links


def _thread_at(subagents: Sequence[_Placed], issue_id: int, at: datetime) -> str | None:
    """The subagent thread active at *at* (its activity covers it, within the slack), else ``None`` (main).

    Only a thread whose activity there is anchored on *issue_id* counts (a
    background subagent on another issue did not make the main thread's
    mark), and only when exactly one does. Otherwise the mark stays on the
    main row. A row's span runs from its first to its last segment.
    """
    on_issue = {
        p.thread_key
        for p in subagents
        if p.anchor.issue_id == issue_id and p.first - MARK_MATCH_SLACK <= at <= p.last + MARK_MATCH_SLACK
    }
    return next(iter(on_issue)) if len(on_issue) == 1 else None


# ---------------------------------------------------------------------------
# Matching windows to client sessions by marks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarkEvidence:
    """One instant a window marked an issue, and one client session that worked on the issue around then."""

    window_id: int
    issue_id: int
    at: datetime
    external_session_id: str
    #: The AI tool of the evidence (the usage entry's or activity row's ``tool_slug``).
    tool_slug: str | None


@dataclass(frozen=True)
class WindowMatch:
    """The client sessions one window is matched to: per session, the ``(issue, instant)`` marks that matched it."""

    sessions: Mapping[str, frozenset[tuple[int, datetime]]]

    def evidence(self, external_session_id: str) -> int:
        """The number of the window's marks (issues) that matched *external_session_id*."""
        return len({issue for issue, _at in self.sessions.get(external_session_id, frozenset())})


def other_tool(client_name: str | None, tool_slug: str | None, tool_prefixes: Sequence[str]) -> bool:
    """Whether a window of client *client_name* is a recognised AI tool other than *tool_slug*'s.

    A Codex connection never matches a Claude Code session, whatever it marked.
    Unknown clients and tools are not told apart.
    """
    if not client_name or not tool_slug:
        return False
    name, tool = client_name.lower(), tool_slug.lower()
    window_tool = next((prefix for prefix in tool_prefixes if name.startswith(prefix)), None)
    return window_tool is not None and not tool.startswith(window_tool)


#: How many parents up a session tree is followed; deeper (or circular) chains are not trusted.
MAX_TREE_DEPTH = 64


@dataclass(frozen=True)
class SessionTree:
    """The parent each client session of one account names, and its AI tool, as far as they are known.

    Read from the main rows (``parent_external_session_id``, ``tool_slug``),
    with the rebuilding session's own values taken from its sources. A
    session missing from *parents* has no known parent: the top of its own
    tree until its row names one.
    """

    parents: Mapping[str, str | None] = field(default_factory=dict)
    tools: Mapping[str, str | None] = field(default_factory=dict)

    def chain(self, external_session_id: str) -> tuple[str, ...] | None:
        """*external_session_id* and its ancestors, nearest first; ``None`` when the chain loops or is too deep."""
        chain = [external_session_id]
        while (parent := self.parents.get(chain[-1])) is not None:
            if parent in chain or len(chain) >= MAX_TREE_DEPTH:
                return None
            chain.append(parent)
        return tuple(chain)

    def top(self, external_session_id: str) -> str:
        """The tree *external_session_id* is in, named by its topmost known session (itself when untrusted)."""
        chain = self.chain(external_session_id)
        return chain[-1] if chain else external_session_id

    def common_ancestor(self, sessions: Iterable[str]) -> str | None:
        """The lowest session that is *sessions* or above each of them; ``None`` when they share no tree.

        One session is its own answer. A parent and its child give the
        parent, two siblings their parent. An untrusted chain, or chains
        that do not agree on the answer, give ``None``.
        """
        unique = sorted(set(sessions))
        if len(unique) == 1:
            return unique[0]
        chains = [self.chain(s) for s in unique]
        if not chains or any(c is None for c in chains):
            return None
        sets = [set(c) for c in chains if c is not None]
        common = set.intersection(*sets)
        lowest = {next((s for s in c if s in common), None) for c in chains if c is not None}
        return lowest.pop() if len(lowest) == 1 else None


def match_windows(
    evidence: Iterable[MarkEvidence],
    client_names: Mapping[int, str | None],
    tool_prefixes: Sequence[str] = (),
    tree: SessionTree | None = None,
) -> dict[int, WindowMatch]:
    """Which client sessions each window is matched to, from the evidence of its marks.

    A mark instant that exactly one client session explains matches that
    session. One that several sessions of one session *tree* explain at once
    (a parent and the child it spawned, two siblings, sharing a connection)
    matches their lowest common ancestor: the call came from that run, which
    thread made it cannot be told. One that sessions of two or more trees
    explain (two terminals on one issue) matches none of them, and the
    window is not matched to any session of those trees at all, whatever its
    other marks say: a wrong match is worse than none. The marks a window
    matched to sessions of one tree all go to their lowest common ancestor;
    a window whose marks match different trees at different times is matched
    to one session of each (several conversations over one connection).
    Evidence of another AI tool than the window's client is ignored. An
    ancestor that only the tree names (no evidence of its own) must have a
    main row whose tool is the window's client's: one without a row yet, or
    of another tool, blocks its tree from the window like a mark of two
    trees. Windows without a match are left out.
    """
    tree = tree or SessionTree()
    explained: dict[tuple[int, int, datetime], set[str]] = {}
    for item in evidence:
        if other_tool(client_names.get(item.window_id), item.tool_slug, tool_prefixes):
            continue
        explained.setdefault((item.window_id, item.issue_id, item.at), set()).add(item.external_session_id)

    def owner_of(window_id: int, sessions: set[str]) -> str | None:
        owner = tree.common_ancestor(sessions)
        if owner is None or owner in sessions:
            return owner
        # An ancestor only the tree names has no evidence of its own: it needs a row whose tool fits the window.
        tool = tree.tools.get(owner)
        if tool is None or other_tool(client_names.get(window_id), tool, tool_prefixes):
            return None
        return owner

    resolved: dict[int, dict[str, dict[str, set[tuple[int, datetime]]]]] = {}
    blocked: dict[int, set[str]] = {}
    for (window_id, issue_id, at), sessions in explained.items():
        tops = {tree.top(s) for s in sessions}
        owner = owner_of(window_id, sessions) if len(tops) == 1 else None
        if owner is None:
            blocked.setdefault(window_id, set()).update(tops)
            continue
        by_owner = resolved.setdefault(window_id, {}).setdefault(tops.pop(), {})
        by_owner.setdefault(owner, set()).add((issue_id, at))
    matches: dict[int, WindowMatch] = {}
    for window_id, by_tree in resolved.items():
        kept: dict[str, frozenset[tuple[int, datetime]]] = {}
        for top, by_owner in by_tree.items():
            if top in blocked.get(window_id, set()):
                continue
            owner = owner_of(window_id, set(by_owner))
            if owner is not None:
                kept[owner] = frozenset(mark for marks in by_owner.values() for mark in marks)
        if kept:
            matches[window_id] = WindowMatch(kept)
    return matches


def marks_for(
    external_session_id: str,
    marks: Sequence[MarkSource],
    matches: Mapping[int, WindowMatch],
) -> list[MarkSource]:
    """The marks that link client session *external_session_id*.

    Every mark of a declaring window and of a window matched to this session
    alone (the window is this session's connection). Of a window matched to
    several client sessions, only the marks that matched this one, at the
    instants that matched it.
    """
    kept: list[MarkSource] = []
    for mark in marks:
        match = matches.get(mark.agent_session_id)
        if match is None or set(match.sessions) == {external_session_id}:
            kept.append(mark)
            continue
        instants = sorted(at for issue, at in match.sessions.get(external_session_id, ()) if issue == mark.issue_id)
        if instants:
            kept.append(MarkSource(mark.agent_session_id, mark.project_id, mark.issue_id, instants[0], instants[-1]))
    return kept


def activity_counters(row: Mapping[str, Any] | Any) -> tuple[int, ...]:
    """The counter columns of an activity row read as a mapping, in ``COUNTER_COLUMNS`` order."""
    return tuple(_int(row[name]) for name in COUNTER_COLUMNS)
