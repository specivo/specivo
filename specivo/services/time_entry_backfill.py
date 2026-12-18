"""Mark past agent-logged time entries from the security audit log.

Time entries record how they were written (``source``, ``api_key_id``,
``agent_session_id``), but entries written before those columns existed are
all ``manual``, also the ones an agent logged through MCP under a person's
account. Every successful MCP time logging wrote an audit row in the same
transaction as the entry, so the two share their creation time. This module
finds, for each such ``manual`` entry, the audit row it came from and, when the
match is unambiguous, sets the marker: ``source = 'mcp'``, the audit row's
agent session (when it still exists) and that session's API key.

Matching (:func:`match_entries`, pure):

- Candidate audit rows are ``time_logged`` events of the ``log_time`` tool or
  the ``timer`` tool (a stop that logged an entry). A failed tool call rolls
  back with its audit row, and refusals are other event types, so neither can
  match.
- An audit row and an entry are a pair when they have the same user, their
  creation times are at most :data:`MATCH_WINDOW` apart, and the details the
  audit row carries agree with the entry: the hours, the project key (current
  or a former key) and, for ``log_time``, the issue (none, or a reference that
  names the entry's issue now or before a move or key change).
- An entry is matched when it has exactly one pair and that audit row pairs
  with no other entry, of any source, inside or outside the examined range.
  Every other case is left alone and counted: ``ambiguous`` (several
  candidates on either side), ``disagreeing`` (audit rows near it, none whose
  details fit, for example hours edited later) or ``without audit row``
  (nothing near it, for example older than the audit retention).

Only ``manual`` entries without key and session, of accounts that are not
service accounts, are examined: service accounts' entries already count as
agent-logged, and imported, REST and MCP entries already say how they were
written. The update writes the three marker columns only (``updated_at`` is
kept), re-checks that the entry is still unmarked and unchanged, and runs one
group of audit rows per transaction, so a second run finds nothing to change.
A dry run reads in read-only transactions.

The run is driven by the audit rows, which are few and indexed by time:
``time_entries`` has no index on its creation time, so walking the entries
and looking up neighbours per batch would re-read heavy users' entries again
and again.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Integer, Numeric, and_, cast, column, func, or_, select, text, tuple_, update, values
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.core.sql_ids import id_in
from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.time_entry import TIME_ENTRY_SOURCE_MANUAL, TIME_ENTRY_SOURCE_MCP, TimeEntry
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent

#: How far apart an entry's and its audit row's creation times may be. Both are
#: written in one transaction (``now()``), so real pairs are 0 s apart; a wider
#: window would only let unrelated rows pair.
MATCH_WINDOW = timedelta(seconds=1)

#: The MCP tools whose ``time_logged`` audit rows stand for a new time entry.
TIME_LOGGING_TOOLS: tuple[str, ...] = ("log_time", "timer")

#: Audit rows per group (one transaction each).
DEFAULT_BATCH_SIZE = 500

#: Rows per VALUES list in one statement (asyncpg allows 32767 bind parameters).
_VALUES_CHUNK = 2000


class Outcome(StrEnum):
    """What the matcher concluded for one examined entry."""

    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"
    DISAGREEING = "disagreeing"
    WITHOUT_AUDIT_ROW = "without_audit_row"


@dataclass(frozen=True, slots=True)
class EntryFacts:
    """What the matcher needs of a time entry.

    ``issue_refs`` holds every reference that names the entry's issue (upper
    case: the current display key, former display keys, the key under former
    project keys and the bare id); empty without an issue. ``project_keys``
    holds the project's current and former keys, upper case.
    """

    id: int
    user_id: int
    created_at: datetime
    hours: Decimal
    has_issue: bool
    issue_refs: frozenset[str] = frozenset()
    project_keys: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class AuditFacts:
    """What the matcher needs of a ``time_logged`` audit row of an MCP time tool."""

    id: int
    user_id: int
    created_at: datetime
    agent_session_id: int | None
    details: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Decision:
    """The outcome for one examined entry and, when matched, its audit row."""

    outcome: Outcome
    audit: AuditFacts | None = None


def _norm(value: Any) -> str | None:
    """*value* as a stripped upper-case string; None for anything but a non-blank string."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip().upper()
    return cleaned or None


def details_agree(audit: AuditFacts, entry: EntryFacts) -> bool:
    """Whether every detail the audit row records fits the entry.

    A detail the row does not carry is not checked; one it carries in a form
    that cannot be read never fits (no guessing).
    """
    details = audit.details
    if "hours" in details:
        raw = details["hours"]
        try:
            hours = Decimal(str(raw)) if raw is not None else None
        except InvalidOperation:
            return False
        if hours is None or not hours.is_finite() or hours != entry.hours:
            return False
    if "project_key" in details and details["project_key"] is not None:
        key = _norm(details["project_key"])
        if key is None or key not in entry.project_keys:
            return False
    if "issue_ref" in details:
        ref = details["issue_ref"]
        if ref is None or (isinstance(ref, str) and not ref.strip()):
            if entry.has_issue:
                return False
        else:
            normalized = _norm(ref)
            if not entry.has_issue or normalized is None or normalized not in entry.issue_refs:
                return False
    return True


class _ByUser:
    """Rows of one kind grouped by user and sorted by creation time, for window lookups."""

    def __init__(self, rows: Iterable[Any]) -> None:
        grouped: dict[int, list[Any]] = defaultdict(list)
        for row in rows:
            grouped[row.user_id].append(row)
        self._rows = {uid: sorted(items, key=lambda r: (r.created_at, r.id)) for uid, items in grouped.items()}
        self._times = {uid: [r.created_at for r in items] for uid, items in self._rows.items()}

    def near(self, user_id: int, at: datetime, window: timedelta) -> list[Any]:
        rows = self._rows.get(user_id)
        if not rows:
            return []
        times = self._times[user_id]
        lo = bisect.bisect_left(times, at - window)
        hi = bisect.bisect_right(times, at + window)
        return rows[lo:hi]


def match_entries(
    examined: Sequence[EntryFacts],
    neighbours: Sequence[EntryFacts],
    audits: Sequence[AuditFacts],
    window: timedelta = MATCH_WINDOW,
) -> dict[int, Decision]:
    """Decide for every examined entry whether exactly one audit row stands for it.

    *neighbours* are all entries (any source, any date) near the audit rows,
    examined or not: an audit row that fits two entries matches neither.
    Returns a :class:`Decision` per examined entry id.
    """
    entries_by_id = {e.id: e for e in neighbours}
    for entry in examined:
        entries_by_id.setdefault(entry.id, entry)
    entry_index = _ByUser(entries_by_id.values())
    audit_index = _ByUser(audits)

    fitting_entries: dict[int, int] = {}

    def entries_fitting(audit: AuditFacts) -> int:
        if audit.id not in fitting_entries:
            fitting_entries[audit.id] = sum(
                1 for e in entry_index.near(audit.user_id, audit.created_at, window) if details_agree(audit, e)
            )
        return fitting_entries[audit.id]

    decisions: dict[int, Decision] = {}
    for entry in examined:
        near = audit_index.near(entry.user_id, entry.created_at, window)
        if not near:
            decisions[entry.id] = Decision(Outcome.WITHOUT_AUDIT_ROW)
            continue
        fitting = [a for a in near if details_agree(a, entry)]
        if not fitting:
            decisions[entry.id] = Decision(Outcome.DISAGREEING)
        elif len(fitting) == 1 and entries_fitting(fitting[0]) == 1:
            decisions[entry.id] = Decision(Outcome.MATCHED, fitting[0])
        else:
            decisions[entry.id] = Decision(Outcome.AMBIGUOUS)
    return decisions


# ---------------------------------------------------------------------------
# Database side
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class BackfillCounts:
    """What a run found and, with ``apply``, changed. Counts only, no entry content."""

    examined: int = 0
    matched: int = 0
    ambiguous: int = 0
    disagreeing: int = 0
    without_audit_row: int = 0
    marked: int = 0
    batches: int = 0

    def add(self, decisions: Iterable[Decision]) -> None:
        for decision in decisions:
            self.examined += 1
            match decision.outcome:
                case Outcome.MATCHED:
                    self.matched += 1
                case Outcome.AMBIGUOUS:
                    self.ambiguous += 1
                case Outcome.DISAGREEING:
                    self.disagreeing += 1
                case Outcome.WITHOUT_AUDIT_ROW:
                    self.without_audit_row += 1


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _Scope:
    """Which entries a run examines: unmarked ``manual`` entries of people, created in ``[start, end)`` (UTC)."""

    start: datetime | None = None
    end: datetime | None = None

    @classmethod
    def of(cls, since: date | None, until: date | None) -> _Scope:
        return cls(
            _day_start(since) if since is not None else None,
            _day_start(until + timedelta(days=1)) if until is not None else None,
        )

    def clause(self) -> list[Any]:
        conditions: list[Any] = [
            TimeEntry.source == TIME_ENTRY_SOURCE_MANUAL,
            TimeEntry.api_key_id.is_(None),
            TimeEntry.agent_session_id.is_(None),
            TimeEntry.user_id.in_(select(User.id).where(User.is_service_account.is_(False))),
        ]
        if self.start is not None:
            conditions.append(TimeEntry.created_at >= self.start)
        if self.end is not None:
            conditions.append(TimeEntry.created_at < self.end)
        return conditions

    def examines(self, row: Any) -> bool:
        """The Python form of :meth:`clause`, for a row loaded with those columns."""
        return (
            row.source == TIME_ENTRY_SOURCE_MANUAL
            and row.api_key_id is None
            and row.agent_session_id is None
            and not row.is_service_account
            and (self.start is None or row.created_at >= self.start)
            and (self.end is None or row.created_at < self.end)
        )


def _audit_from_row(r: Any) -> AuditFacts:
    return AuditFacts(
        id=r.id,
        user_id=r.user_id,
        created_at=r.created_at,
        agent_session_id=r.agent_session_id,
        details=r.details if isinstance(r.details, dict) else {},
    )


async def _audit_page(
    session: AsyncSession, scope: _Scope, after: tuple[datetime, int] | None, limit: int
) -> list[AuditFacts]:
    """The next *limit* MCP time-logging audit rows by ``(created_at, id)``, near the scope's creation range.

    Served by ``ix_security_audit_event_type_created``; the date bounds also
    let PostgreSQL skip the monthly partitions outside the range.
    """
    conditions: list[Any] = [
        SecurityAuditLog.event_type == AuditEvent.TIME_LOGGED.value,
        SecurityAuditLog.details["tool"].astext.in_(TIME_LOGGING_TOOLS),
        SecurityAuditLog.user_id.is_not(None),
    ]
    if scope.start is not None:
        conditions.append(SecurityAuditLog.created_at >= scope.start - MATCH_WINDOW)
    if scope.end is not None:
        conditions.append(SecurityAuditLog.created_at <= scope.end + MATCH_WINDOW)
    if after is not None:
        # The plain bound lets the (event_type, created_at) index start at the cursor; the row compare trims ties.
        conditions.append(SecurityAuditLog.created_at >= after[0])
        conditions.append(tuple_(SecurityAuditLog.created_at, SecurityAuditLog.id) > tuple_(*after))
    rows = await session.execute(
        select(
            SecurityAuditLog.id,
            SecurityAuditLog.user_id,
            SecurityAuditLog.created_at,
            SecurityAuditLog.agent_session_id,
            SecurityAuditLog.details,
        )
        .where(*conditions)
        .order_by(SecurityAuditLog.created_at, SecurityAuditLog.id)
        .limit(limit)
    )
    return [_audit_from_row(r) for r in rows.all()]


def _windows(audits: Sequence[AuditFacts], window: timedelta = MATCH_WINDOW) -> list[tuple[int, datetime, datetime]]:
    """Per user, the audit times widened by *window* and merged where they overlap: ``(user_id, lo, hi)``.

    Every time inside a merged interval is within *window* of one of the
    user's audit rows, so the entries loaded for these intervals are exactly
    the entries some audit row could pair with.
    """
    by_user: dict[int, list[datetime]] = defaultdict(list)
    for audit in audits:
        by_user[audit.user_id].append(audit.created_at)
    out: list[tuple[int, datetime, datetime]] = []
    for user_id, times in by_user.items():
        times.sort()
        lo = hi = times[0]
        for at in times[1:]:
            if at - hi > 2 * window:
                out.append((user_id, lo - window, hi + window))
                lo = at
            hi = at
        out.append((user_id, lo - window, hi + window))
    return out


async def _neighbours(
    session: AsyncSession, audits: Sequence[AuditFacts], scope: _Scope
) -> tuple[list[EntryFacts], set[int]]:
    """Every entry (any source, any date) an audit row of *audits* could pair with, and which are examined."""
    facts: dict[int, EntryFacts] = {}
    examined: set[int] = set()
    windows = _windows(audits)
    # Chunked, so one statement stays far below the driver's bind parameter limit.
    for start in range(0, len(windows), _VALUES_CHUNK):
        win = values(
            column("uid", Integer),
            column("lo", DateTime(timezone=True)),
            column("hi", DateTime(timezone=True)),
            name="win",
        ).data(windows[start : start + _VALUES_CHUNK])
        near = select(TimeEntry.id).join(
            win, and_(TimeEntry.user_id == win.c.uid, TimeEntry.created_at.between(win.c.lo, win.c.hi))
        )
        chunk, chunk_examined = await _load_entry_facts(session, [TimeEntry.id.in_(near)], scope)
        facts.update((e.id, e) for e in chunk)
        examined |= chunk_examined
    return list(facts.values()), examined


async def _load_entry_facts(
    session: AsyncSession, conditions: Sequence[Any], scope: _Scope
) -> tuple[list[EntryFacts], set[int]]:
    """The entries matching *conditions*, with every key that names their issue and project.

    Also returns the ids among them that the run examines (:meth:`_Scope.examines`).
    """
    rows = (
        await session.execute(
            select(
                TimeEntry.id,
                TimeEntry.user_id,
                TimeEntry.created_at,
                TimeEntry.hours,
                TimeEntry.issue_id,
                TimeEntry.project_id,
                Project.key.label("project_key"),
                Issue.project_key.label("issue_project_key"),
                Issue.sequence_number,
                TimeEntry.source,
                TimeEntry.api_key_id,
                TimeEntry.agent_session_id,
                User.is_service_account,
            )
            .join(Project, Project.id == TimeEntry.project_id)
            .join(User, User.id == TimeEntry.user_id)
            .outerjoin(Issue, Issue.id == TimeEntry.issue_id)
            .where(*conditions)
        )
    ).all()
    if not rows:
        return [], set()
    project_ids = {r.project_id for r in rows}
    issue_ids = {r.issue_id for r in rows if r.issue_id is not None}
    issue_projects = {r.issue_project_key.upper() for r in rows if r.issue_project_key}

    project_keys: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        project_keys[r.project_id].add(r.project_key.upper())
    # Former keys of the entries' projects, and of the projects their issues are in now.
    alias_rows = (
        await session.execute(
            select(ProjectKeyAlias.project_id, ProjectKeyAlias.old_key, Project.key)
            .join(Project, Project.id == ProjectKeyAlias.project_id)
            .where(or_(ProjectKeyAlias.project_id.in_(project_ids), Project.key.in_(issue_projects)))
        )
    ).all()
    former_keys_of: dict[str, set[str]] = defaultdict(set)
    for project_id, old_key, current_key in alias_rows:
        project_keys[project_id].add(old_key.upper())
        former_keys_of[current_key.upper()].add(old_key.upper())

    issue_refs: dict[int, set[str]] = defaultdict(set)
    for r in rows:
        if r.issue_id is None:
            continue
        refs = issue_refs[r.issue_id]
        refs.add(str(r.issue_id))
        if r.issue_project_key is not None:
            current = r.issue_project_key.upper()
            refs.add(f"{current}-{r.sequence_number}")
            refs.update(f"{old}-{r.sequence_number}" for old in former_keys_of.get(current, ()))
    if issue_ids:
        moved = await session.execute(
            select(IssueRefAlias.issue_id, IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).where(
                id_in(IssueRefAlias.issue_id, issue_ids)
            )
        )
        for issue_id, old_key, old_seq in moved.all():
            issue_refs[issue_id].add(f"{old_key.upper()}-{old_seq}")

    facts = [
        EntryFacts(
            id=r.id,
            user_id=r.user_id,
            created_at=r.created_at,
            hours=r.hours,
            has_issue=r.issue_id is not None,
            issue_refs=frozenset(issue_refs.get(r.issue_id, ())) if r.issue_id is not None else frozenset(),
            project_keys=frozenset(project_keys[r.project_id]),
        )
        for r in rows
    ]
    return facts, {r.id for r in rows if scope.examines(r)}


async def _mark(session: AsyncSession, entries: Sequence[EntryFacts], matches: dict[int, AuditFacts]) -> int:
    """Mark the matches, a chunk of rows per statement (see :func:`_mark_chunk`)."""
    items = sorted(matches.items())
    marked = 0
    for start in range(0, len(items), _VALUES_CHUNK):
        marked += await _mark_chunk(session, entries, dict(items[start : start + _VALUES_CHUNK]))
    return marked


async def _mark_chunk(session: AsyncSession, entries: Sequence[EntryFacts], matches: dict[int, AuditFacts]) -> int:
    """Set the marker on the matched entries; returns how many were changed.

    The UPDATE re-checks that each entry is still unmarked and still has the
    user, creation time and hours it was matched on, so an entry changed since
    is skipped. The agent session and its API key are looked up in the same
    statement: one deleted meanwhile is simply left out.
    """
    if not matches:
        return 0
    facts = {e.id: e for e in entries}
    data = [
        (entry_id, facts[entry_id].user_id, facts[entry_id].created_at, facts[entry_id].hours, audit.agent_session_id)
        for entry_id, audit in sorted(matches.items())
    ]
    marks = values(
        column("entry_id", Integer),
        column("user_id", Integer),
        column("created_at", DateTime(timezone=True)),
        column("hours", Numeric(8, 2)),
        column("session_id", Integer),
        name="marks",
    ).data(data)
    live_session = select(AgentSession.id).where(AgentSession.id == cast(marks.c.session_id, Integer)).scalar_subquery()
    session_key = (
        select(AgentSession.api_key_id).where(AgentSession.id == cast(marks.c.session_id, Integer)).scalar_subquery()
    )
    result = await session.execute(
        update(TimeEntry)
        .where(
            TimeEntry.id == marks.c.entry_id,
            TimeEntry.user_id == marks.c.user_id,
            TimeEntry.created_at == marks.c.created_at,
            TimeEntry.hours == marks.c.hours,
            TimeEntry.source == TIME_ENTRY_SOURCE_MANUAL,
            TimeEntry.api_key_id.is_(None),
            TimeEntry.agent_session_id.is_(None),
        )
        .values(
            source=TIME_ENTRY_SOURCE_MCP,
            agent_session_id=live_session,
            api_key_id=session_key,
            # Only the marker changes: the entry's own timestamps stay as they were.
            updated_at=TimeEntry.updated_at,
        )
        .returning(TimeEntry.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


async def process_group(
    session: AsyncSession, audits: Sequence[AuditFacts], scope: _Scope, *, apply: bool
) -> tuple[dict[int, Decision], int]:
    """Match the examined entries near one group of audit rows and, with *apply*, mark the matches."""
    neighbours, examined_ids = await _neighbours(session, audits, scope)
    examined = [e for e in neighbours if e.id in examined_ids]
    decisions = match_entries(examined, neighbours, audits)
    marked = 0
    if apply:
        matches = {eid: d.audit for eid, d in decisions.items() if d.outcome is Outcome.MATCHED and d.audit}
        marked = await _mark(session, examined, matches)
    return decisions, marked


Progress = Callable[[BackfillCounts], Awaitable[None]]


async def _audit_groups(
    factory: async_sessionmaker[AsyncSession], scope: _Scope, batch_size: int
) -> AsyncIterator[list[AuditFacts]]:
    """The audit rows in time order, cut into groups of about *batch_size* at gaps wider than two windows.

    No entry lies within the window of audit rows from two groups, and no
    audit row's candidate entries reach into another group, so each group is
    decided on its own.
    """
    group: list[AuditFacts] = []
    after: tuple[datetime, int] | None = None
    while True:
        async with factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            page = await _audit_page(session, scope, after, batch_size)
            await session.rollback()
        if not page:
            break
        for audit in page:
            if len(group) >= batch_size and audit.created_at - group[-1].created_at > 2 * MATCH_WINDOW:
                yield group
                group = []
            group.append(audit)
        after = (page[-1].created_at, page[-1].id)
    if group:
        yield group


async def backfill_time_entry_sources(
    factory: async_sessionmaker[AsyncSession],
    *,
    apply: bool = False,
    since: date | None = None,
    until: date | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    progress: Progress | None = None,
) -> BackfillCounts:
    """Decide every examined entry; with *apply*, mark the matched ones.

    The run is driven by the audit rows (few, and indexed by time) rather than
    by the entries: one count of the examined entries, then one group of audit
    rows at a time, loading only the entries near them. Each group is its own
    transaction, read-only without *apply*; with it, each group's marks are
    committed before the next, so an interrupted run keeps what it did and a
    re-run continues.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    scope = _Scope.of(since, until)
    counts = BackfillCounts()
    async with factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        total = await session.scalar(select(func.count()).select_from(TimeEntry).where(*scope.clause())) or 0
        await session.rollback()
    near = 0
    async for group in _audit_groups(factory, scope, batch_size):
        async with factory() as session:
            if not apply:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            decisions, marked = await process_group(session, group, scope, apply=apply)
            if apply:
                await session.commit()
            else:
                await session.rollback()
        decided = [d for d in decisions.values() if d.outcome is not Outcome.WITHOUT_AUDIT_ROW]
        near += len(decided)
        counts.add(decided)
        counts.marked += marked
        counts.batches += 1
        if progress is not None:
            await progress(counts)
    counts.examined = total
    counts.without_audit_row = max(0, total - near)
    return counts
