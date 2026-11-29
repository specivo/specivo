"""Which thread of a client session made each Specivo step of its connections.

Pure functions (no database access). Audit rows are written live on the
connection window, and subagents call Specivo over their parent's
connection, so a row does not say which thread made the call. It is assigned
after the fact, from the threads' reported timelines (work activity):

- the threads whose timeline covers the row's time, within
  :data:`STEP_SLACK`, are its candidates. A main thread's ``subagent``
  segments are waits for a subagent and do not count as cover; a step
  inside such a wait (without slack) is not the main thread's at all, even
  when the slack of its neighbouring work reaches it;
- exactly one candidate: that thread (``thread_time``);
- several: the one candidate, if exactly one, that worked on the issue the
  row names (``thread_time``);
- otherwise the main thread, as not assigned (``connection``). A row that
  several threads might have made, a subagent among them, is ``contested``.

The rebuild uses :func:`assign_steps` for the stored step counts and the
session page for its list of steps: on the same rows and the same timelines
(as of the last rebuild) both give the same answer.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

#: How far (seconds) a step may lie outside a thread's timeline segment and still be that thread's.
#: The reporter writes times to the second, the audit row is written while the tool runs.
STEP_SLACK_SECONDS = 5
STEP_SLACK = timedelta(seconds=STEP_SLACK_SECONDS)
#: At most this many audit rows of a session's connections are read, the newest first.
STEP_READ_LIMIT = 5000

#: How a step was assigned (``agent_work_sessions.steps_basis`` uses the same words for a row).
BASIS_THREAD_TIME = "thread_time"
BASIS_CONNECTION = "connection"
BASIS_NONE = "none"

#: The timeline category of a main thread waiting for a subagent.
WAIT_CATEGORY = "subagent"


@dataclass(frozen=True)
class StepRow:
    """One audit row of a session's connections, as the assignment reads it.

    ``issues``: the existing issues the row names (ids). ``link``: the
    ``(project, issue)`` link its step counts on, or ``None`` when it counts
    on no link (it names no issue, or several: :func:`link_of`).
    """

    id: int
    at: datetime
    issues: frozenset[int] = frozenset()
    link: tuple[int, int] | None = None


@dataclass(frozen=True)
class ThreadTimeline:
    """One thread of a client session (``thread`` ``None``: the main thread), its cover and its issues."""

    thread: str | None
    #: Sorted, merged ``(start, end)`` spans, already widened by :data:`STEP_SLACK`.
    spans: tuple[tuple[datetime, datetime], ...]
    #: The issues the thread worked on (its ``worked`` links): what tells parallel threads apart.
    issues: frozenset[int] = frozenset()
    #: A main thread's waits for a subagent, sorted and merged, not widened.
    waits: tuple[tuple[datetime, datetime], ...] = ()
    _starts: tuple[datetime, ...] = field(default=(), repr=False, compare=False)
    _wait_starts: tuple[datetime, ...] = field(default=(), repr=False, compare=False)

    def covers(self, at: datetime) -> bool:
        if self._waiting(at):
            return False
        index = bisect_right(self._starts, at) - 1
        return index >= 0 and self.spans[index][1] >= at

    def _waiting(self, at: datetime) -> bool:
        index = bisect_right(self._wait_starts, at) - 1
        return index >= 0 and self.waits[index][1] >= at


@dataclass(frozen=True)
class Assignment:
    """Where one step goes: ``thread`` (``None``: the main row), how, and whether threads competed for it."""

    thread: str | None
    basis: str
    contested: bool = False

    @property
    def assigned(self) -> bool:
        """Assigned to a thread by its time (not left on the parent as unassigned)."""
        return self.basis == BASIS_THREAD_TIME


UNASSIGNED = Assignment(None, BASIS_CONNECTION)
_CONTESTED = Assignment(None, BASIS_CONNECTION, contested=True)


def timeline(
    thread: str | None,
    segments: Iterable[tuple[datetime, datetime, str]],
    issues: Iterable[int] = (),
) -> ThreadTimeline:
    """The :class:`ThreadTimeline` of *thread* from its timeline segments ``(start, end, category)``.

    A main thread's waits for a subagent (category ``subagent``) are not
    cover; they are kept apart, and a step inside one is never the main thread's.
    """
    work: list[tuple[datetime, datetime]] = []
    waiting: list[tuple[datetime, datetime]] = []
    for start, end, category in segments:
        if thread is None and category == WAIT_CATEGORY:
            waiting.append((start, end))
        else:
            work.append((start - STEP_SLACK, end + STEP_SLACK))
    merged, waits = _merge(work), _merge(waiting)
    return ThreadTimeline(
        thread=thread,
        spans=merged,
        issues=frozenset(issues),
        waits=waits,
        _starts=tuple(start for start, _end in merged),
        _wait_starts=tuple(start for start, _end in waits),
    )


def _merge(spans: Iterable[tuple[datetime, datetime]]) -> tuple[tuple[datetime, datetime], ...]:
    merged: list[tuple[datetime, datetime]] = []
    for start, end in sorted(s for s in spans if s[0] <= s[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _instant(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_segments(value: Any) -> list[tuple[datetime, datetime, str]]:
    """The ``(start, end, category)`` segments of a work activity row's ``timeline`` JSON; bad ones are skipped."""
    out: list[tuple[datetime, datetime, str]] = []
    for item in value or ():
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        start, end = _instant(item[0]), _instant(item[1])
        if start is not None and end is not None and start <= end:
            out.append((start, end, str(item[2])))
    return out


def threads_of(
    timelines: Iterable[tuple[str | None, Any]],
    issues: Mapping[str | None, Iterable[int]],
    threads: Iterable[str | None] = (),
) -> list[ThreadTimeline]:
    """The :class:`ThreadTimeline` of each thread from ``(thread, timeline JSON)`` pairs of its activity rows.

    *issues*: the issues each thread worked on. *threads*: threads to include
    even without a timeline row (they then cover nothing).
    """
    segments: dict[str | None, list[tuple[datetime, datetime, str]]] = {thread: [] for thread in threads}
    for thread, value in timelines:
        segments.setdefault(thread, []).extend(parse_segments(value))
    return [
        timeline(thread, items, issues.get(thread, ()))
        for thread, items in sorted(segments.items(), key=lambda kv: (kv[0] is not None, kv[0] or ""))
    ]


def has_timeline(threads: Sequence[ThreadTimeline]) -> bool:
    """Whether any thread reported a timeline: steps can be assigned by time (``thread_time``)."""
    return any(t.spans for t in threads)


def assign_step(row: StepRow, threads: Sequence[ThreadTimeline]) -> Assignment:
    """Where *row* goes (see the module docstring)."""
    candidates = [t for t in threads if t.covers(row.at)]
    if not candidates:
        return UNASSIGNED
    if len(candidates) == 1:
        return Assignment(candidates[0].thread, BASIS_THREAD_TIME)
    on_issue = [t for t in candidates if row.issues and t.issues & row.issues]
    if len(on_issue) == 1:
        return Assignment(on_issue[0].thread, BASIS_THREAD_TIME)
    if any(t.thread is not None for t in candidates):
        return _CONTESTED
    return UNASSIGNED  # pragma: no cover - one main thread is one candidate


def assign_steps(rows: Iterable[StepRow], threads: Sequence[ThreadTimeline]) -> dict[int, Assignment]:
    """The :class:`Assignment` of every row of *rows*, by row id."""
    return {row.id: assign_step(row, threads) for row in rows}


@dataclass
class StepTally:
    """The steps one row (thread) of a session has on one link, and when."""

    count: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None

    def add(self, at: datetime) -> None:
        self.count += 1
        self.first_at = at if self.first_at is None else min(self.first_at, at)
        self.last_at = at if self.last_at is None else max(self.last_at, at)


@dataclass
class StepCounts:
    """The steps of a client session per thread and per ``(thread, project, issue)`` link."""

    by_thread: dict[str | None, int] = field(default_factory=dict)
    by_link: dict[tuple[str | None, int, int | None], StepTally] = field(default_factory=dict)
    #: Steps several threads might have made, left on the main row (``contested``).
    contested: int = 0
    unassigned: int = 0


def count_steps(rows: Iterable[StepRow], assignments: Mapping[int, Assignment]) -> StepCounts:
    """Tally *rows* by the thread *assignments* gave them, and by the link each row counts on."""
    counts = StepCounts()
    for row in rows:
        assignment = assignments.get(row.id, UNASSIGNED)
        thread = assignment.thread
        counts.by_thread[thread] = counts.by_thread.get(thread, 0) + 1
        if not assignment.assigned:
            counts.unassigned += 1
            counts.contested += assignment.contested
        if row.link is not None:
            key = (thread, row.link[0], row.link[1])
            counts.by_link.setdefault(key, StepTally()).add(row.at)
    return counts


def link_of(named: Sequence[tuple[int, int]]) -> tuple[int, int] | None:
    """The link a step counts on from the ``(issue, project)`` pairs its row names.

    One issue: that issue in its project. None: no link (a call that names no
    issue, such as a search or a listing, does not tie the session to the
    project; it would make a session visible to every reader of the project).
    Several: no link, since a reader who may see one of them but not another
    must not count the step at all.
    """
    if len(named) == 1:
        issue_id, issue_project = named[0]
        return (issue_project, issue_id)
    return None


def named_pairs(value: Any) -> list[tuple[int, int]]:
    """The ``(issue id, project id)`` pairs of a ``jsonb_agg`` of ``[id, project_id]`` arrays (or ``None``)."""
    pairs: set[tuple[int, int]] = set()
    for item in value or ():
        if isinstance(item, (list, tuple)) and len(item) == 2:
            try:
                pairs.add((int(item[0]), int(item[1])))
            except TypeError, ValueError:
                continue
    return sorted(pairs)


__all__ = [
    "BASIS_CONNECTION",
    "BASIS_NONE",
    "BASIS_THREAD_TIME",
    "STEP_READ_LIMIT",
    "STEP_SLACK",
    "STEP_SLACK_SECONDS",
    "UNASSIGNED",
    "Assignment",
    "StepCounts",
    "StepRow",
    "StepTally",
    "ThreadTimeline",
    "assign_step",
    "assign_steps",
    "count_steps",
    "has_timeline",
    "link_of",
    "named_pairs",
    "timeline",
]
