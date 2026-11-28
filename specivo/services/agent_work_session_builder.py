"""What one client session's rows and links in the agent sessions read model should be.

Pure functions over the rows read from the sources (no database access), so
the rebuild (``AgentWorkSessionService.rebuild``) only compares and writes.

One client session is ``(user_id, external_session_id)``. Its sources:

- usage entries with that session id (excluded ones too: exclusion is a
  report matter, the session still worked there);
- work activity rows with that session id, one per thread, day and issue
  segment, each anchored to one of those entries;
- the connection windows linked to it: those that declare the id, and those
  matched to it by issue marks; and the marks of those windows.

The plan is one main row (``thread`` ``None``) and one row per subagent
thread, and the links of each row:

- a thread's activity rows link it to their anchor entries' issue
  (``via_activity``);
- usage entries on an issue (or on a project without an issue) that no
  thread's activity covers link the main row (``via_usage``);
- the windows' marks link the main row (``via_mark``).

A cleared activity record (no timeline, every count zero) names no work: a
thread whose every record is cleared gets no row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from specivo.core.agent_activity_ingest import LEVEL_COMMITS, LEVEL_NAMES
from specivo.models.agent_work_activity import COUNTER_COLUMNS
from specivo.models.agent_work_session import (
    IDENTITY_DECLARED,
    IDENTITY_REPORTER,
    THREAD_MAIN,
    THREAD_SUBAGENT,
)

_NAME_LEVELS = frozenset({LEVEL_NAMES, LEVEL_COMMITS})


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


@dataclass
class LinkPlan:
    via_usage: bool = False
    via_activity: bool = False
    via_mark: bool = False
    first_at: datetime | None = None
    last_at: datetime | None = None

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
    """The rows and links of one client session from its sources; ``None`` when no source names it."""
    declared = [w for w in windows if w.declared]
    if not entries and not declared:
        return None
    by_id = {entry.id: entry for entry in entries}
    # A cleared record names no work, and one whose anchor is not among the entries cannot be placed.
    working = [_Placed(a, by_id[a.usage_entry_id]) for a in activities if not a.cleared and a.usage_entry_id in by_id]
    main = _main_row(external_session_id, entries, working, windows, marks)
    plan = SessionPlan(main=main, declared_windows=frozenset(w.id for w in declared))
    plan.subagents = _subagent_rows(main, working)
    plan.links = _links(entries, working, marks)
    return plan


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
            *(moment for w in windows for moment in (w.started_at, w.last_activity_at)),
            *(moment for m in marks for moment in (m.first_marked_at, m.last_marked_at)),
        ]
    )
    if span is None:  # pragma: no cover - the caller checked that entries or declaring windows exist
        raise ValueError("A client session without sources has no main row")
    by_window = _newest_first(windows, lambda w: (w.last_activity_at, w.id))
    by_entry = _newest_first(entries, lambda e: (e.last, e.id))
    client = next((w for w in by_window if w.client_name), None)
    # Ended when every window ended (a session known only from the reporter has no end).
    ended = [w.ended_at for w in windows]
    ended_at = max(e for e in ended if e is not None) if ended and None not in ended else None
    tool_slug = by_entry[0].tool_slug if by_entry else (working[0].activity.tool_slug if working else None)
    # The newest declaration of a parent wins, then the newest entry naming one.
    parents = [w.parent_external_session_id for w in by_window if w.declared]
    parents += [e.parent_session_id for e in by_entry]
    parent = next((p for p in parents if p and p != external_session_id), None)
    return RowPlan(
        thread=None,
        thread_kind=THREAD_MAIN,
        identity=IDENTITY_REPORTER if entries else IDENTITY_DECLARED,
        started_at=span[0],
        last_activity_at=span[1],
        ended_at=ended_at,
        tool_slug=tool_slug,
        client_name=client.client_name if client is not None else None,
        client_version=client.client_version if client is not None else None,
        agent_type=None,
        parent_external_session_id=parent,
    )


def _subagent_rows(main: RowPlan, working: Sequence[_Placed]) -> dict[str, RowPlan]:
    threads: dict[str, list[_Placed]] = {}
    for placed in working:
        if placed.thread_key is not None:
            threads.setdefault(placed.thread_key, []).append(placed)
    rows: dict[str, RowPlan] = {}
    for thread, group in threads.items():
        typed = [p.activity for p in group if p.activity.level in _NAME_LEVELS and p.activity.agent_type]
        newest = max(typed, key=lambda a: (a.usage_date, a.updated_at), default=None)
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
        )
    return rows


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
    for mark in marks:
        link = links.setdefault((None, mark.project_id, mark.issue_id), LinkPlan())
        link.via_mark = True
        link.widen(mark.first_marked_at, mark.last_marked_at)
    return links


def activity_counters(row: Mapping[str, Any] | Any) -> tuple[int, ...]:
    """The counter columns of an activity row read as a mapping, in ``COUNTER_COLUMNS`` order."""
    return tuple(_int(row[name]) for name in COUNTER_COLUMNS)
