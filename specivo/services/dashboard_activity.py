"""The grouped activity of the home dashboard.

What the viewer may see, by the rules of :mod:`specivo.services.dashboard_service`:
the journals of visible issues and readable wikis (private notes for
administrators only), time entries as far as the viewer may read them, issues
created and commits linked to visible issues. Consecutive events of one actor
on one target fold into a group.

Each source is bounded by ``LIMIT``. The journal feed reads recent windows
first (:data:`ACTIVITY_WINDOWS`), through the time index
``ix_journals_created_at_id``, so it never sorts every journal the viewer can
reach.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, func, not_, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.core.sql_ids import id_in
from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus
from specivo.models.project import Project
from specivo.models.repository import IssueCommitLink, RepositoryCommit
from specivo.models.time_entry import AGENT_TIME_ENTRY_SOURCES, TimeEntry
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.dashboard_service import _FINISHED, DashboardScope
from specivo.services.recent_windows import newest_in_windows
from specivo.services.time_entry_service import TimeEntryService, agent_logged_clause

#: Activity filters: everyone, agents (service accounts and work done through an API key), people.
ACTIVITY_FILTERS: tuple[str, ...] = ("all", "agents", "people")
#: Events read per activity source; the merged feed keeps the newest of them.
ACTIVITY_SOURCE_LIMIT = 60
#: Events the grouped feed is built from.
ACTIVITY_EVENTS_LIMIT = 60
#: Windows the journal feed reads until one holds a page (``recent_windows``; None: no bound).
ACTIVITY_WINDOWS: tuple[timedelta | None, ...] = (timedelta(days=7), timedelta(days=90), None)
#: Groups shown.
ACTIVITY_GROUPS_LIMIT = 8


# ---------------------------------------------------------------------------
# Grouped activity
# ---------------------------------------------------------------------------


@dataclass
class ActivityEvent:
    """One thing that happened: ``kind`` is updated, status, comment, resolved, created, time, wiki or commit."""

    ts: datetime
    kind: str
    user_id: int
    via_key: int | None
    target: tuple[str, int]
    text: str = ""
    hours: Decimal = Decimal(0)
    activity: str = ""
    #: Written through an API key or MCP even when the key is gone (a time entry's ``source``).
    via_agent: bool = False


@dataclass
class ActivityGroup:
    """Consecutive events by one actor on one issue or wiki page."""

    actor: str
    is_agent: bool
    is_service_account: bool
    via_client: str | None
    target_kind: str
    target_key: str
    target_title: str
    target_url: str
    events: list[ActivityEvent] = field(default_factory=list)

    @property
    def last_at(self) -> datetime:
        return self.events[0].ts

    def count(self, *kinds: str) -> int:
        return sum(1 for e in self.events if e.kind in kinds)

    @property
    def hours(self) -> Decimal:
        return sum((e.hours for e in self.events if e.kind == "time"), Decimal(0))

    @property
    def activities(self) -> list[str]:
        return sorted({e.activity for e in self.events if e.kind == "time" and e.activity})


def _actor_filter(who: str, is_sa: Any, via_key: Any | None) -> list[ColumnElement[bool]]:
    """The SQL filter of an activity source for *who*; *via_key* is the source's API key column, if any."""
    if who == "agents":
        return [is_sa.is_(True) if via_key is None else or_(is_sa.is_(True), via_key.is_not(None))]
    if who == "people":
        return [is_sa.is_(False)] if via_key is None else [is_sa.is_(False), via_key.is_(None)]
    return []


def _time_actor_filter(who: str) -> list[ColumnElement[bool]]:
    """``_actor_filter`` for time entries: an agent's entry is an agent-logged one (``agent_logged_clause``)."""
    if who == "agents":
        return [agent_logged_clause()]
    if who == "people":
        return [not_(agent_logged_clause())]
    return []


async def activity_groups(
    session: AsyncSession,
    scope: DashboardScope,
    who: str = "all",
    *,
    groups_limit: int = ACTIVITY_GROUPS_LIMIT,
    actor_id: int | None = None,
) -> list[ActivityGroup]:
    """The newest activity the viewer may see, consecutive events by one actor on one target folded into a group.

    Sources: issue and wiki journals, time entries, issues created and
    commits linked to issues (by their matched account). An event is an
    agent's when its account is a service account or it came through an API
    key (journals record the key). Each source is read up to
    :data:`ACTIVITY_SOURCE_LIMIT` rows; the merged feed keeps the newest
    :data:`ACTIVITY_EVENTS_LIMIT` events. With *actor_id* only that account's events
    are read (what the viewer may see of them).
    """
    if not scope.project_ids:
        return []
    who = who if who in ACTIVITY_FILTERS else "all"
    visible_issues = scope.visible_issue_ids()
    events = await _journal_events(session, scope, who, actor_id)
    events += await _time_events(session, scope, who, visible_issues, actor_id)
    events += await _created_events(session, scope, who, actor_id)
    events += await _commit_events(session, who, visible_issues, actor_id)
    events.sort(key=lambda e: e.ts, reverse=True)
    events = events[:ACTIVITY_EVENTS_LIMIT]
    return await _fold(session, scope, events, groups_limit)


def _journal_feed_stmt(scope: DashboardScope, who: str, actor_id: int | None) -> Any:
    """The newest journals the viewer may read, newest first, unlimited: visible issues (joined) and readable wikis."""
    stmt = (
        select(Journal)
        .join(User, User.id == Journal.user_id)
        .outerjoin(Issue, Issue.id == Journal.issue_id)
        .options(selectinload(Journal.details))
        .where(
            id_in(Journal.project_id, scope.project_ids),
            ~Journal.is_description_baseline,
            or_(
                and_(Journal.issue_id.is_not(None), scope.issue_visible()),
                and_(Journal.wiki_page_id.is_not(None), id_in(Journal.project_id, scope.wiki_project_ids)),
            ),
            *_actor_filter(who, User.is_service_account, Journal.api_key_id),
            *([Journal.user_id == actor_id] if actor_id is not None else []),
        )
        .order_by(Journal.created_at.desc(), Journal.id.desc())
    )
    # Private notes are shown to administrators only, as on the issue page.
    if not acts_as_admin(scope.user):
        stmt = stmt.where(Journal.is_private.is_(False))
    return stmt


async def _newest_journals(session: AsyncSession, stmt: Any) -> list[Journal]:
    """*stmt*'s rows, read window by window (:data:`ACTIVITY_WINDOWS`) until one holds a full page."""
    return await newest_in_windows(session, stmt, Journal.created_at, ACTIVITY_SOURCE_LIMIT, ACTIVITY_WINDOWS)


async def _journal_events(
    session: AsyncSession, scope: DashboardScope, who: str, actor_id: int | None = None
) -> list[ActivityEvent]:
    """Issue changes and comments, and wiki edits."""
    journals = await _newest_journals(session, _journal_feed_stmt(scope, who, actor_id))
    finished = {
        str(sid): name
        for sid, name in (
            await session.execute(select(IssueStatus.id, IssueStatus.name).where(IssueStatus.category.in_(_FINISHED)))
        ).all()
    }
    status_names = {str(sid): name for sid, name in (await session.execute(select(IssueStatus.id, IssueStatus.name)))}
    events: list[ActivityEvent] = []
    for j in journals:
        events.extend(_journal_to_events(j, finished, status_names))
    return events


def _journal_to_events(j: Journal, finished: dict[str, str], status_names: dict[str, str]) -> list[ActivityEvent]:
    """A wiki edit; or an issue's status change, resolution or update, then its comment."""
    target = ("issue", j.issue_id) if j.issue_id is not None else ("wiki", j.wiki_page_id or 0)

    def event(kind: str, text: str = "") -> ActivityEvent:
        return ActivityEvent(
            ts=j.created_at, kind=kind, user_id=j.user_id, via_key=j.api_key_id, target=target, text=text
        )

    if target[0] == "wiki":
        return [event("wiki")]
    events: list[ActivityEvent] = []
    status = next((d for d in j.details if d.prop_key == "status_id"), None)
    if status is not None and status.new_value in finished:
        events.append(event("resolved", finished[status.new_value]))
    elif status is not None:
        events.append(event("status", status_names.get(status.new_value or "", "")))
    elif j.details:
        events.append(event("updated"))
    if j.notes:
        events.append(event("comment", " ".join(j.notes.split())[:80]))
    return events


async def _time_events(
    session: AsyncSession, scope: DashboardScope, who: str, visible_issues: Any, actor_id: int | None = None
) -> list[ActivityEvent]:
    """Time logged on visible issues, as far as the viewer may see time entries."""
    te_stmt = (
        select(TimeEntry)
        .join(User, User.id == TimeEntry.user_id)
        .options(selectinload(TimeEntry.activity))
        .where(
            id_in(TimeEntry.project_id, scope.project_ids),
            TimeEntry.issue_id.in_(visible_issues),
            *_time_actor_filter(who),
            *([TimeEntry.user_id == actor_id] if actor_id is not None else []),
        )
        .order_by(TimeEntry.created_at.desc(), TimeEntry.id.desc())
        .limit(ACTIVITY_SOURCE_LIMIT)
    )
    te_visible = await TimeEntryService().visible_entries_clause_any(session, scope.user)
    if te_visible is not None:
        te_stmt = te_stmt.where(te_visible)
    return [
        ActivityEvent(
            ts=te.created_at,
            kind="time",
            user_id=te.user_id,
            via_key=te.api_key_id,
            via_agent=te.source in AGENT_TIME_ENTRY_SOURCES,
            target=("issue", te.issue_id or 0),
            hours=Decimal(te.hours),
            activity=te.activity.name if te.activity else "",
        )
        for te in (await session.execute(te_stmt)).scalars()
    ]


async def _created_events(
    session: AsyncSession, scope: DashboardScope, who: str, actor_id: int | None = None
) -> list[ActivityEvent]:
    """Issues created."""
    created_stmt = (
        select(Issue.id, Issue.author_id, Issue.created_at)
        .join(User, User.id == Issue.author_id)
        .where(
            scope.issue_visible(),
            *_actor_filter(who, User.is_service_account, None),
            *([Issue.author_id == actor_id] if actor_id is not None else []),
        )
        .order_by(Issue.created_at.desc(), Issue.id.desc())
        .limit(ACTIVITY_SOURCE_LIMIT)
    )
    return [
        ActivityEvent(ts=created_at, kind="created", user_id=author_id, via_key=None, target=("issue", issue_id))
        for issue_id, author_id, created_at in (await session.execute(created_stmt)).all()
    ]


async def _commit_events(
    session: AsyncSession, who: str, visible_issues: Any, actor_id: int | None = None
) -> list[ActivityEvent]:
    """Commits linked to issues, by the account their author was matched to."""
    commit_stmt = (
        select(
            IssueCommitLink.issue_id,
            RepositoryCommit.matched_user_id,
            func.coalesce(RepositoryCommit.committed_at, RepositoryCommit.created_at),
            RepositoryCommit.sha,
            RepositoryCommit.message,
        )
        .join(RepositoryCommit, RepositoryCommit.id == IssueCommitLink.commit_id)
        .join(User, User.id == RepositoryCommit.matched_user_id)
        .where(
            IssueCommitLink.issue_id.in_(visible_issues),
            *_actor_filter(who, User.is_service_account, None),
            *([RepositoryCommit.matched_user_id == actor_id] if actor_id is not None else []),
        )
        .order_by(func.coalesce(RepositoryCommit.committed_at, RepositoryCommit.created_at).desc())
        .limit(ACTIVITY_SOURCE_LIMIT)
    )
    events: list[ActivityEvent] = []
    for issue_id, user_id, ts, sha, message in (await session.execute(commit_stmt)).all():
        if user_id is None:
            continue
        first_line = (message or "").strip().splitlines()[0][:80] if (message or "").strip() else ""
        events.append(
            ActivityEvent(
                ts=ts,
                kind="commit",
                user_id=user_id,
                via_key=None,
                target=("issue", issue_id),
                text=f"{sha[:7]} {first_line}".strip(),
            )
        )
    return events


_Run = tuple[tuple[int, bool, tuple[str, int]], list[ActivityEvent]]


async def _fold(
    session: AsyncSession,
    scope: DashboardScope,  # noqa: ARG001
    events: list[ActivityEvent],
    groups_limit: int,
) -> list[ActivityGroup]:
    """Fold consecutive events of one actor (and key) on one target into groups, and label them."""
    runs = _runs(events, groups_limit)
    if not runs:
        return []
    labels = await _FoldLabels.load(session, runs)
    groups = [labels.group(run) for run in runs]
    return [g for g in groups if g is not None]


@dataclass
class _FoldLabels:
    """What the groups of a fold are labelled with, each looked up once."""

    users: dict[int, Any]
    issues: dict[int, tuple[str, str]]
    pages: dict[int, tuple[str, str, str]]
    clients: dict[int, str]

    @classmethod
    async def load(cls, session: AsyncSession, runs: list[_Run]) -> _FoldLabels:
        users = await _fold_users(session, {key[0] for key, _ in runs})
        issues = await _fold_issues(session, {key[2][1] for key, _ in runs if key[2][0] == "issue"})
        pages = await _fold_pages(session, {key[2][1] for key, _ in runs if key[2][0] == "wiki"})
        clients = await _key_clients(session, {e.via_key for _, evs in runs for e in evs if e.via_key is not None})
        return cls(users, issues, pages, clients)

    def group(self, run: _Run) -> ActivityGroup | None:
        """The run as a group; None when its user or target is gone or hidden."""
        (user_id, via, target), evs = run
        user = self.users.get(user_id)
        labelled = _target_label(target, self.issues, self.pages)
        if user is None or labelled is None:
            return None
        is_sa = bool(user.is_service_account)
        via_key = next((e.via_key for e in evs if e.via_key is not None), None)
        target_key, title, url = labelled
        return ActivityGroup(
            actor=user.login if is_sa else (user.display_name or user.login),
            is_agent=is_sa or via,
            is_service_account=is_sa,
            via_client=(self.clients.get(via_key, "") if via_key is not None else None) if via else None,
            target_kind=target[0],
            target_key=target_key,
            target_title=title,
            target_url=url,
            events=evs,
        )


def _runs(events: list[ActivityEvent], groups_limit: int) -> list[_Run]:
    """Consecutive events with one (user, keyed or not, target), at most *groups_limit* runs."""
    runs: list[_Run] = []
    for event in events:
        key = (event.user_id, event.via_key is not None or event.via_agent, event.target)
        if runs and runs[-1][0] == key:
            runs[-1][1].append(event)
        elif len(runs) < groups_limit:
            runs.append((key, [event]))
        else:
            break
    return runs


async def _fold_users(session: AsyncSession, user_ids: set[int]) -> dict[int, Any]:
    rows = await session.execute(
        select(User.id, User.login, User.display_name, User.is_service_account).where(User.id.in_(user_ids))
    )
    return {u.id: u for u in rows.all()}


async def _fold_issues(session: AsyncSession, issue_ids: set[int]) -> dict[int, tuple[str, str]]:
    """Issue id → (display key, subject)."""
    if not issue_ids:
        return {}
    rows = await session.execute(
        select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.subject).where(Issue.id.in_(issue_ids))
    )
    return {iid: (f"{pkey}-{seq}", subject) for iid, pkey, seq, subject in rows.all()}


async def _fold_pages(session: AsyncSession, wiki_ids: set[int]) -> dict[int, tuple[str, str, str]]:
    """Wiki page id → (title, slug, project key)."""
    if not wiki_ids:
        return {}
    rows = await session.execute(
        select(WikiPage.id, WikiPage.title, WikiPage.slug, Project.key)
        .join(Wiki, WikiPage.wiki_id == Wiki.id)
        .join(Project, Wiki.project_id == Project.id)
        .where(WikiPage.id.in_(wiki_ids))
    )
    return {pid: (title, slug, pkey) for pid, title, slug, pkey in rows.all()}


async def _key_clients(session: AsyncSession, key_ids: set[int]) -> dict[int, str]:
    """API key id → the client of its latest session, which names the agent ("via claude-code")."""
    if not key_ids:
        return {}
    latest = (
        select(AgentSession.api_key_id, AgentSession.client_name)
        .where(AgentSession.api_key_id.in_(key_ids), AgentSession.client_name.is_not(None))
        .ext(distinct_on(AgentSession.api_key_id))
        .order_by(AgentSession.api_key_id, AgentSession.last_activity_at.desc())
    )
    return {kid: name or "" for kid, name in (await session.execute(latest)).all() if kid is not None}


def _target_label(
    target: tuple[str, int], issues: dict[int, tuple[str, str]], pages: dict[int, tuple[str, str, str]]
) -> tuple[str, str, str] | None:
    """(key, title, URL) of an issue or wiki page target; None when it is gone or hidden."""
    if target[0] == "issue":
        if target[1] not in issues:
            return None
        target_key, title = issues[target[1]]
        return target_key, title, f"/issue/{target_key}/"
    if target[1] not in pages:
        return None
    title, slug, pkey = pages[target[1]]
    return pkey, title, f"/projects/{pkey}/wiki/{slug}/"


__all__ = [
    "ACTIVITY_EVENTS_LIMIT",
    "ACTIVITY_FILTERS",
    "ACTIVITY_GROUPS_LIMIT",
    "ACTIVITY_SOURCE_LIMIT",
    "ACTIVITY_WINDOWS",
    "ActivityEvent",
    "ActivityGroup",
    "activity_groups",
]
