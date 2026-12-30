"""The evidence trail of an agent's write: the searches, reads and writes its session made before it.

Design: wiki "Agent Evidence Trail Design". A read over data Specivo already
stores; nothing is captured for it:

- The write names the agent session (connection window) it was made in:
  ``agent_session_id`` on history entries, wiki versions and issues
  (``acted_for_stamps``), ``created_agent_session_id`` on decisions.
- The trail is that session's audit rows (``security_audit_logs``, one index:
  ``ix_security_audit_agent_session_created``) from before the write's time.
  The write and its own audit row share the transaction time, so the write
  itself is not in it. Each row is classified once (``evidence_trail_kinds``).
- It starts at the previous write to the same item by that session, found in
  the written rows themselves (the item's history entries, its creation, its
  wiki versions), not in the audit log: that write's audit row is the trail's
  oldest entry, marked as the boundary. Without one it starts at the session
  start. It holds at most :data:`TRAIL_LIMIT` entries.
- A search entry lists which of the results its impression (``search_impressions``,
  joined by the row's ``event_id``) holds were read later in the trail: the
  same rule as the replay's agent opens, credited to the latest search that
  returned the item.

Who may see a trail (:func:`open_trail`): the person the agent worked for (or the
key's own person), a project manager (``manage_project``; an agent only while its
person holds it too) and an administrator, and only of a write they may read.
Every entry is checked again for the viewer when it is read: rows naming an issue
or wiki page they cannot see now, rows of a project they cannot read, and rows
about meetings (for anyone but the person and administrators) are not shown and
are reported only as "some steps are not visible", never counted. Search text
is shown to the person and administrators only (``audit_search_text``).

Retention: an entry older than the shorter of the impression retention and the
audit log retention is never shown, and a write older than that has no trail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import false, func, select, true

from specivo.core.config import get_settings
from specivo.models.project import Project
from specivo.models.search_impression import SearchImpression
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import evidence_trail_kinds as kinds
from specivo.services.agent_step_attribution import named_pairs
from specivo.services.audit_issue_refs import named_issues_column
from specivo.services.evidence_trail_writes import TrailWrite
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    import uuid
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.decision import Decision
    from specivo.models.journal import Journal
    from specivo.models.user import User
    from specivo.models.wiki import WikiContent

#: The most entries a trail holds.
TRAIL_LIMIT = 50
#: Days in a month of the audit retention, for the shorter of the two retentions: the shortest
#: month, so the trail never reaches past an audit partition that may already be dropped.
_DAYS_PER_MONTH = 28


def retention_days() -> int:
    """Days a trail reaches back: the shorter of impression and audit log retention (audit ``0`` keeps all)."""
    settings = get_settings()
    days = [settings.search_impression_retention_days]
    if settings.audit_log_retention_months > 0:
        days.append(settings.audit_log_retention_months * _DAYS_PER_MONTH)
    return min(days)


def cutoff(now: datetime | None = None) -> datetime:
    """The oldest time a trail entry may have."""
    return (now or datetime.now(UTC)) - timedelta(days=retention_days())


def has_trail(agent_session_id: int | None, at: datetime, now: datetime | None = None) -> bool:
    """Whether a write made at *at* in agent session *agent_session_id* still has a trail."""
    return agent_session_id is not None and at >= cutoff(now)


# ---------------------------------------------------------------------------
# Who may see it
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Viewer:
    """What the reader of a trail is to its write: the agent's person, an administrator, a project manager.

    ``project_id`` is the write's project; ``limited`` a call with a project-limited key.
    """

    user: User
    own: bool
    admin: bool
    manager: bool
    project_id: int
    limited: bool = False

    @property
    def allowed(self) -> bool:
        return self.own or self.admin or self.manager


def is_own(user: User, author_id: int | None, on_behalf_of_id: int | None) -> bool:
    """Whether *user* is the person a write's agent acted for (its key's own person when it acts for nobody).

    An agent that works for a person reads as that person: it sees the trails its person sees.
    """
    from specivo.services import acting_principal

    subject = acting_principal.person_acted_for(user.id) or user.id
    return subject == (on_behalf_of_id if on_behalf_of_id is not None else author_id)


async def viewer_of(session: AsyncSession, user: User, write: TrailWrite) -> Viewer:
    """How *user* stands to *write* (one permission check, none for the agent's own person)."""
    from specivo.services import agent_read_guard
    from specivo.services.api_key_scope import is_global_admin, is_limited_key
    from specivo.services.permission_service import Permission

    own = is_own(user, write.author_id, write.on_behalf_of_id)
    admin = is_global_admin(user)
    manager = admin or await agent_read_guard.holds(session, user, Permission.MANAGE_PROJECT, write.project_id)
    return Viewer(user, own, admin, manager, write.project_id, is_limited_key())


async def open_trail(session: AsyncSession, user: User, ref: str, version: int | None = None) -> TrailWrite:
    """The write *ref* names, for *user* to read its trail.

    The same 404 (``NotFoundError``) for a ref that names nothing *user* may
    read, a write with no trail (made in no agent session, or past retention)
    and a trail *user* may not open: the answer never tells a reader of the
    write whether an agent session made it.
    """
    from specivo.core.exceptions import NotFoundError
    from specivo.services.evidence_trail_writes import resolve

    write = await resolve(session, user, ref, version)
    if not has_trail(write.agent_session_id, write.at) or not (await viewer_of(session, user, write)).allowed:
        raise NotFoundError("No evidence trail you may open for this write")
    return write


@dataclass(frozen=True, slots=True)
class Written:
    """A row of a page that may offer its trail: its id, agent session, author, person acted for and time."""

    id: int
    agent_session_id: int | None
    author_id: int | None
    on_behalf_of_id: int | None
    at: datetime


async def offered_ids(session: AsyncSession, user: User, project_id: int, rows: list[Written]) -> set[int]:
    """The ids among *rows* (writes of project *project_id*) whose trail *user* may open.

    For a page listing several writes of one project (an issue's history): at
    most one permission check, and none when no row has a trail.
    """
    from specivo.services import agent_read_guard
    from specivo.services.api_key_scope import is_global_admin
    from specivo.services.permission_service import Permission

    now = datetime.now(UTC)
    candidates = [row for row in rows if has_trail(row.agent_session_id, row.at, now)]
    if not candidates:
        return set()
    manager = is_global_admin(user) or await agent_read_guard.holds(
        session, user, Permission.MANAGE_PROJECT, project_id
    )
    return {row.id for row in candidates if manager or is_own(user, row.author_id, row.on_behalf_of_id)}


async def journal_ids(session: AsyncSession, user: User, project_id: int, journals: Iterable[Journal]) -> set[int]:
    """The history entries among *journals* (of project *project_id*) whose trail *user* may open."""
    if user.is_anonymous:
        return set()
    rows = [Written(j.id, j.agent_session_id, j.user_id, j.on_behalf_of_id, j.created_at) for j in journals]
    return await offered_ids(session, user, project_id, rows)


async def wiki_version_ids(
    session: AsyncSession, user: User, project_id: int, versions: Iterable[WikiContent]
) -> set[int]:
    """The wiki versions among *versions* (of project *project_id*) whose trail *user* may open."""
    if user.is_anonymous:
        return set()
    rows = [Written(v.id, v.agent_session_id, v.author_id, v.on_behalf_of_id, v.created_at) for v in versions]
    return await offered_ids(session, user, project_id, rows)


async def decision_has_trail(session: AsyncSession, user: User, decision: Decision) -> bool:
    """Whether *user* may open the trail of how *decision* was recorded."""
    if user.is_anonymous:
        return False
    row = Written(
        decision.id,
        decision.created_agent_session_id,
        decision.created_by_id,
        decision.created_on_behalf_of_id,
        decision.created_at,
    )
    return bool(await offered_ids(session, user, decision.project_id, [row]))


# ---------------------------------------------------------------------------
# The trail
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TrailEntry:
    """One step of the trail as the viewer may see it."""

    at: datetime
    kind: kinds.Kind
    action: str
    target: str | None = None
    #: The search text; None for a reader it is not shown to.
    query: str | None = None
    mode: str | None = None
    result_count: int | None = None
    #: Items this search returned that the agent read later in the trail (their refs as the reads named them).
    opened: list[str] = field(default_factory=list)
    #: The previous write to the same item: where the trail starts.
    boundary: bool = False


@dataclass(slots=True)
class Trail:
    """The trail of one write, newest entry first."""

    write: TrailWrite
    entries: list[TrailEntry]
    #: Some steps were left out for the viewer (never how many).
    hidden: bool
    #: More steps came before the oldest entry than the trail holds.
    truncated: bool
    #: The agent session page the viewer may open for the session, if any.
    session_row_id: int | None = None
    retention_days: int = 0


@dataclass(frozen=True, slots=True)
class _Row:
    at: datetime
    event_type: str
    project_id: int | None
    details: dict[str, Any]
    event_id: uuid.UUID | None
    issues: frozenset[int]
    visible: bool


async def read(session: AsyncSession, user: User, write: TrailWrite, viewer: Viewer | None = None) -> Trail:
    """The trail of *write* for *user*, who may open it (:func:`open_trail`). A fixed number of queries."""
    from specivo.services.evidence_trail_writes import previous_write_at

    viewer = viewer or await viewer_of(session, user, write)
    since = await previous_write_at(session, write)
    rows, truncated = await _rows(session, user, write, since)
    rows, boundary = _with_boundary(rows, since)
    readable = await _readable_projects(session, user, {r.project_id for r in rows if r.project_id is not None})
    entries: list[TrailEntry] = []
    shown: list[_Row] = []
    hidden = False
    for row in rows:
        kind = kinds.kind_of(row.event_type, row.details)
        if kind is None:
            continue
        if not _shows(row, viewer, readable):
            hidden = True
            continue
        entries.append(_entry(row, kind, boundary=row is boundary, typed=_may_read_query(row, viewer)))
        shown.append(row)
    await _add_opens(session, entries, shown)
    session_row = await _session_row(session, user, write) if viewer.manager else None
    return Trail(write, entries, hidden, truncated, session_row, retention_days())


async def _rows(
    session: AsyncSession, user: User, write: TrailWrite, since: datetime | None
) -> tuple[list[_Row], bool]:
    """The session's audit rows before the write (from *since* on), newest first, each with whether it names
    nothing hidden; and whether older rows were left out."""
    from specivo.services.agent_work_session_reads import hidden_steps_clause

    audit = SecurityAuditLog
    clause = await hidden_steps_clause(session, user)
    visible = func.coalesce(clause, false()) if clause is not None else true()
    conditions = [
        audit.agent_session_id == write.agent_session_id,
        audit.created_at < write.at,
        audit.created_at >= max(cutoff(), since) if since is not None else audit.created_at >= cutoff(),
    ]
    result = await session.execute(
        select(
            audit.created_at,
            audit.event_type,
            audit.project_id,
            audit.details,
            audit.event_id,
            named_issues_column().label("named"),
            visible.label("visible"),
        )
        .where(*conditions)
        .order_by(audit.created_at.desc(), audit.id.desc())
        .limit(TRAIL_LIMIT + 1)
    )
    rows = [
        _Row(
            at=at,
            event_type=event_type,
            project_id=project_id,
            details=details if isinstance(details, dict) else {},
            event_id=event_id,
            issues=frozenset(issue for issue, _project in named_pairs(named)),
            visible=bool(is_visible),
        )
        for at, event_type, project_id, details, event_id, named, is_visible in result.all()
    ]
    return rows[:TRAIL_LIMIT], len(rows) > TRAIL_LIMIT


def _with_boundary(rows: list[_Row], since: datetime | None) -> tuple[list[_Row], _Row | None]:
    """*rows* (newest first) with the previous write's own rows (at *since*) reduced to its write row.

    A write and its audit row share the transaction time, so the rows at *since*
    are that call's; its write row is the boundary. A previous write with no
    audit row at its time (a REST write, logged after the response) leaves no
    boundary entry: the trail then simply starts after it.
    """
    if since is None:
        return rows, None
    before = [row for row in rows if row.at > since]
    at_since = [row for row in rows if row.at == since and kinds.kind_of(row.event_type, row.details) == kinds.WRITE]
    if not at_since:
        return before, None
    return [*before, at_since[0]], at_since[0]


async def _readable_projects(session: AsyncSession, user: User, project_ids: set[int]) -> set[int]:
    """The projects among *project_ids* whose issues or wiki *user* may read."""
    from specivo.core.sql_ids import id_in
    from specivo.services.permission_service import Permission, projects_granting

    if not project_ids:
        return set()
    projects = list((await session.execute(select(Project).where(id_in(Project.id, project_ids)))).scalars())
    issues = await projects_granting(session, user, projects, Permission.VIEW_ISSUES, module=True)
    wikis = await projects_granting(session, user, projects, Permission.VIEW_WIKI, module=True)
    return issues | wikis


def _shows(row: _Row, viewer: Viewer, readable: set[int]) -> bool:
    """Whether *viewer* may see the entry of *row* now.

    The person and administrators see the rows of every project they may read
    and the project-less rows; a manager only the write's project (the agent
    session page's rule: managing one project oversees no work elsewhere); a
    project-limited key no project-less row. Project-less rows of the tools that
    name no project (``PROJECT_FREE_TOOLS``) show to all of them.
    """
    if not row.visible:
        return False
    if kinds.is_meeting_row(row.details) and not (viewer.own or viewer.admin):
        return False
    overseer = viewer.manager and not (viewer.own or viewer.admin)
    if row.project_id is not None:
        return row.project_id in readable and (not overseer or row.project_id == viewer.project_id)
    return not (overseer or viewer.limited) or _project_free(row)


def _project_free(row: _Row) -> bool:
    from specivo.services.agent_session_service import PROJECT_FREE_TOOLS

    return kinds.tool_of(row.details) in PROJECT_FREE_TOOLS


def _may_read_query(row: _Row, viewer: Viewer) -> bool:
    """Whether *viewer* is shown what was typed: an administrator, or the write's person unless it was for another.

    An agent may be given to another person while its session goes on.
    """
    from specivo.services.audit_search_text import person_of

    typed_for = person_of(row.details)
    return viewer.admin or (viewer.own and (typed_for is None or is_own(viewer.user, None, typed_for)))


def _entry(row: _Row, kind: kinds.Kind, *, boundary: bool, typed: bool) -> TrailEntry:
    """The entry of *row*; with *typed*, the search text too."""
    entry = TrailEntry(
        at=row.at,
        kind=kind,
        action=kinds.action_of(row.event_type, row.details),
        target=kinds.target_of(row.details),
        boundary=boundary,
    )
    if kind == kinds.SEARCH:
        _fill_search(entry, row, typed=typed)
    return entry


def _fill_search(entry: TrailEntry, row: _Row, *, typed: bool) -> None:
    """The search's mode and result count, and with *typed* its text."""
    details = row.details
    mode, count, query = details.get("mode"), details.get("result_count"), details.get("query")
    entry.mode = mode if isinstance(mode, str) else None
    entry.result_count = count if isinstance(count, int) else None
    entry.query = query if typed and isinstance(query, str) and query else None


async def _add_opens(session: AsyncSession, entries: list[TrailEntry], rows: list[_Row]) -> None:
    """For each shown search with an impression, the results the agent read later in the trail (one query)."""
    search_ids = [r.event_id for r, e in zip(rows, entries, strict=True) if e.kind == kinds.SEARCH and r.event_id]
    if not search_ids:
        return
    found = await session.execute(
        select(SearchImpression.id, SearchImpression.results).where(SearchImpression.id.in_(search_ids))
    )
    returned = {sid: _issue_ids(results) for sid, results in found.all()}
    _credit_reads(list(zip(rows, entries, strict=True)), returned)


def _credit_reads(steps: list[tuple[_Row, TrailEntry]], returned: dict[Any, set[int]]) -> None:
    """Credit each read to the latest search before it whose impression returned the issue it read.

    *steps* are newest first; *returned* holds the issues each search (by its id) returned.
    """
    latest: dict[int, TrailEntry] = {}
    for row, entry in reversed(steps):
        if entry.kind == kinds.SEARCH and row.event_id in returned:
            latest.update(dict.fromkeys(returned[row.event_id], entry))
        elif row.event_type == AuditEvent.ISSUE_READ and entry.target:
            # Only the read of one issue (a list names every issue it returned, read or not).
            _note_open(entry.target, row.issues, latest)


def _note_open(target: str, issues: frozenset[int], latest: dict[int, TrailEntry]) -> None:
    for issue_id in issues:
        search = latest.get(issue_id)
        if search is not None and target not in search.opened:
            search.opened.append(target)


def _issue_ids(results: Any) -> set[int]:
    """The issue ids among an impression's result refs (``issue:12``)."""
    ids: set[int] = set()
    for result in results or ():
        ref = result.get("ref") if isinstance(result, dict) else None
        kind, _sep, value = str(ref or "").partition(":")
        if kind == "issue" and value.isdigit():
            ids.add(int(value))
    return ids


async def _session_row(session: AsyncSession, user: User, write: TrailWrite) -> int | None:
    """The agent session page of the write's session that *user* may open in its project, if any."""
    from specivo.services import agent_work_session_reads as reads

    project = await session.get(Project, write.project_id)  # in the identity map after _readable_projects
    if project is None or write.agent_session_id is None:
        return None
    ids = await reads.sessions_of_window_for(session, project, user, write.agent_session_id)
    return ids[0] if ids else None


__all__ = [
    "TRAIL_LIMIT",
    "Trail",
    "TrailEntry",
    "Viewer",
    "Written",
    "cutoff",
    "decision_has_trail",
    "has_trail",
    "journal_ids",
    "offered_ids",
    "open_trail",
    "read",
    "retention_days",
    "viewer_of",
    "wiki_version_ids",
]
