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
kept), re-checks that the entry is still unmarked, and runs one batch per
transaction, so a second run finds nothing to change. A dry run reads in a
read-only transaction.
"""

from __future__ import annotations

import bisect
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from sqlalchemy import BigInteger, Integer, and_, cast, column, or_, select, text, update, values
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.time_entry import TIME_ENTRY_SOURCE_MANUAL, TIME_ENTRY_SOURCE_MCP, TimeEntry
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent

#: How far apart an entry's and its audit row's creation times may be. Both are
#: written in one transaction (``now()``), so real pairs are 0 s apart.
MATCH_WINDOW = timedelta(seconds=5)

#: The MCP tools whose ``time_logged`` audit rows stand for a new time entry.
TIME_LOGGING_TOOLS: tuple[str, ...] = ("log_time", "timer")

#: Entries examined per batch (one transaction each).
DEFAULT_BATCH_SIZE = 500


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


def _examined_clause(since: date | None, until: date | None) -> list[Any]:
    """The entries a run looks at: unmarked ``manual`` entries of people, in the optional creation range (UTC)."""
    conditions: list[Any] = [
        TimeEntry.source == TIME_ENTRY_SOURCE_MANUAL,
        TimeEntry.api_key_id.is_(None),
        TimeEntry.agent_session_id.is_(None),
        TimeEntry.user_id.in_(select(User.id).where(User.is_service_account.is_(False))),
    ]
    if since is not None:
        conditions.append(TimeEntry.created_at >= _day_start(since))
    if until is not None:
        conditions.append(TimeEntry.created_at < _day_start(until + timedelta(days=1)))
    return conditions


def _ranges_per_user(rows: Iterable[tuple[int, datetime]], margin: timedelta) -> dict[int, tuple[datetime, datetime]]:
    """Per user, the span from the earliest to the latest time, widened by *margin* on both sides."""
    spans: dict[int, tuple[datetime, datetime]] = {}
    for user_id, at in rows:
        lo, hi = spans.get(user_id, (at, at))
        spans[user_id] = (min(lo, at), max(hi, at))
    return {uid: (lo - margin, hi + margin) for uid, (lo, hi) in spans.items()}


def _per_user_window(created: Any, user: Any, spans: dict[int, tuple[datetime, datetime]]) -> Any:
    return or_(*(and_(user == uid, created >= lo, created <= hi) for uid, (lo, hi) in spans.items()))


async def _load_audits(session: AsyncSession, batch: Sequence[tuple[int, int, datetime]]) -> list[AuditFacts]:
    """The MCP time-logging audit rows near the batch's entries (same user, within the window)."""
    spans = _ranges_per_user(((uid, at) for _, uid, at in batch), MATCH_WINDOW)
    if not spans:
        return []
    rows = await session.execute(
        select(
            SecurityAuditLog.id,
            SecurityAuditLog.user_id,
            SecurityAuditLog.created_at,
            SecurityAuditLog.agent_session_id,
            SecurityAuditLog.details,
        ).where(
            SecurityAuditLog.event_type == AuditEvent.TIME_LOGGED.value,
            SecurityAuditLog.details["tool"].astext.in_(TIME_LOGGING_TOOLS),
            _per_user_window(SecurityAuditLog.created_at, SecurityAuditLog.user_id, spans),
        )
    )
    return [
        AuditFacts(
            id=r.id,
            user_id=r.user_id,
            created_at=r.created_at,
            agent_session_id=r.agent_session_id,
            details=r.details if isinstance(r.details, dict) else {},
        )
        for r in rows.all()
        if r.user_id is not None
    ]


async def _load_entry_facts(session: AsyncSession, conditions: Sequence[Any]) -> list[EntryFacts]:
    """The entries matching *conditions*, with every key that names their issue and project."""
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
            )
            .join(Project, Project.id == TimeEntry.project_id)
            .outerjoin(Issue, Issue.id == TimeEntry.issue_id)
            .where(*conditions)
        )
    ).all()
    if not rows:
        return []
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
                IssueRefAlias.issue_id.in_(issue_ids)
            )
        )
        for issue_id, old_key, old_seq in moved.all():
            issue_refs[issue_id].add(f"{old_key.upper()}-{old_seq}")

    return [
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


async def _sessions_and_keys(session: AsyncSession, session_ids: set[int]) -> dict[int, int | None]:
    """The agent sessions among *session_ids* that still exist, with their API key."""
    if not session_ids:
        return {}
    rows = await session.execute(
        select(AgentSession.id, AgentSession.api_key_id).where(AgentSession.id.in_(session_ids))
    )
    return {sid: key_id for sid, key_id in rows.all()}


async def _mark(session: AsyncSession, matches: dict[int, AuditFacts]) -> int:
    """Set the marker on the matched entries still unmarked; returns how many were changed."""
    if not matches:
        return 0
    existing = await _sessions_and_keys(
        session, {a.agent_session_id for a in matches.values() if a.agent_session_id is not None}
    )
    data = []
    for entry_id, audit in sorted(matches.items()):
        sid = audit.agent_session_id if audit.agent_session_id in existing else None
        data.append((entry_id, sid, existing.get(sid) if sid is not None else None))
    marks = values(
        column("entry_id", Integer), column("session_id", Integer), column("key_id", BigInteger), name="marks"
    ).data(data)
    result = await session.execute(
        update(TimeEntry)
        .where(
            TimeEntry.id == marks.c.entry_id,
            TimeEntry.source == TIME_ENTRY_SOURCE_MANUAL,
            TimeEntry.api_key_id.is_(None),
            TimeEntry.agent_session_id.is_(None),
        )
        .values(
            source=TIME_ENTRY_SOURCE_MCP,
            # Cast: a VALUES column of NULLs only has no type of its own.
            agent_session_id=cast(marks.c.session_id, Integer),
            api_key_id=cast(marks.c.key_id, BigInteger),
            # Only the marker changes: the entry's own timestamps stay as they were.
            updated_at=TimeEntry.updated_at,
        )
        .returning(TimeEntry.id)
        .execution_options(synchronize_session=False)
    )
    return len(result.all())


async def process_batch(
    session: AsyncSession, batch: Sequence[tuple[int, int, datetime]], *, apply: bool
) -> tuple[dict[int, Decision], int]:
    """Match one batch of examined entries ``(id, user_id, created_at)`` and, with *apply*, mark the matches."""
    audits = await _load_audits(session, batch)
    batch_ids = [entry_id for entry_id, _, _ in batch]
    if not audits:
        return {entry_id: Decision(Outcome.WITHOUT_AUDIT_ROW) for entry_id in batch_ids}, 0
    near_audits = _ranges_per_user(((a.user_id, a.created_at) for a in audits), MATCH_WINDOW)
    neighbours = await _load_entry_facts(
        session, [_per_user_window(TimeEntry.created_at, TimeEntry.user_id, near_audits)]
    )
    # An examined entry outside every audit row's window has no audit row near it.
    by_id = {e.id: e for e in neighbours}
    examined = [by_id[i] for i in batch_ids if i in by_id]
    decisions = {i: Decision(Outcome.WITHOUT_AUDIT_ROW) for i in batch_ids if i not in by_id}
    decisions.update(match_entries(examined, neighbours, audits))
    marked = 0
    if apply:
        matches = {eid: d.audit for eid, d in decisions.items() if d.outcome is Outcome.MATCHED and d.audit}
        marked = await _mark(session, matches)
    return decisions, marked


Progress = Callable[[BackfillCounts], Awaitable[None]]


async def backfill_time_entry_sources(
    factory: async_sessionmaker[AsyncSession],
    *,
    apply: bool = False,
    since: date | None = None,
    until: date | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    progress: Progress | None = None,
) -> BackfillCounts:
    """Examine the unmarked ``manual`` entries in id order, one transaction per batch.

    Without *apply* every batch runs in a read-only transaction and nothing is
    written. With it, each batch's matches are marked and committed before the
    next batch, so an interrupted run keeps what it did and a re-run continues.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    counts = BackfillCounts()
    conditions = _examined_clause(since, until)
    last_id = 0
    while True:
        async with factory() as session:
            if not apply:
                await session.execute(text("SET TRANSACTION READ ONLY"))
            batch = [
                (r.id, r.user_id, r.created_at)
                for r in (
                    await session.execute(
                        select(TimeEntry.id, TimeEntry.user_id, TimeEntry.created_at)
                        .where(*conditions, TimeEntry.id > last_id)
                        .order_by(TimeEntry.id)
                        .limit(batch_size)
                    )
                ).all()
            ]
            if not batch:
                break
            decisions, marked = await process_batch(session, batch, apply=apply)
            if apply:
                await session.commit()
            else:
                await session.rollback()
        last_id = batch[-1][0]
        counts.add(decisions.values())
        counts.marked += marked
        counts.batches += 1
        if progress is not None:
            await progress(counts)
    return counts
