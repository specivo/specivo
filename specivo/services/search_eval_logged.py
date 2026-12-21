"""The logged searches the replay runs again: their query, who ran them, what was returned and opened.

:func:`load_logged` reads the impressions of a period joined to their
``search_query`` audit rows (the impression's id is the audit row's
``event_id``), which hold the query text. An impression whose audit row is
gone (audit retention, or a failed audit write) has no query and is left out;
so is a filtered search (only the filter names are stored, so it cannot be run
again as it was). The join scans the period's ``search_query`` audit rows by
time (``security_audit_logs.event_id`` has no index): offline only.

Opens:

- web: the ranks stored in ``opened``;
- agents: :func:`add_agent_opens` derives them from the audit rows of the
  same agent session: an ``issue_read`` or ``wiki_read`` within *window* after
  the search, of an item the search returned, credited to the latest earlier
  search of the session that returned it. Nothing is recorded for this when
  the agent searches; it is computed here, when the data is read.

Known gaps of the agent opens: a decision read (``resource_access``) is not
counted, a ``comment:`` result never matches an issue read, and a
``wiki_read`` row without a ``slug`` (from ``context_pack``, ``get_links`` or
``who_knows``) is ignored. A pinned identifier hit is stored with the source
of the side it came back on (``keyword`` in hybrid mode).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.search_impression import SearchImpression
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.security_audit_service import AuditEvent

#: How far apart the impression and its audit row may be stamped (the same transaction: the same now()).
_AUDIT_SLACK = timedelta(hours=1)
_READ_EVENTS = (AuditEvent.ISSUE_READ.value, AuditEvent.WIKI_READ.value)


@dataclass(slots=True)
class LoggedSearch:
    """One logged search with its query text, the refs it returned (in rank order) and the refs opened."""

    search_id: uuid.UUID
    occurred_at: datetime
    user_id: int
    actor_kind: str
    channel: str
    mode: str
    scope: str
    project_id: int | None
    agent_session_id: int | None
    query: str
    results: list[str]
    opened: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class Period:
    """Which logged searches to read: a period, optionally one channel and one actor kind, at most *limit*."""

    since: datetime
    until: datetime
    channel: str | None = None
    actor_kind: str | None = None
    limit: int = 500


def _logged(row: SearchImpression, query: str) -> LoggedSearch:
    ranked = sorted(row.results, key=lambda entry: int(entry["rank"]))
    by_rank = {int(entry["rank"]): str(entry["ref"]) for entry in ranked}
    return LoggedSearch(
        search_id=row.id,
        occurred_at=row.occurred_at,
        user_id=row.user_id or 0,
        actor_kind=row.actor_kind,
        channel=row.channel,
        mode=row.mode,
        scope=row.scope,
        project_id=row.project_id,
        agent_session_id=row.agent_session_id,
        query=query,
        results=[str(entry["ref"]) for entry in ranked],
        opened={by_rank[rank] for rank in row.opened if rank in by_rank},
    )


async def load_logged(session: AsyncSession, period: Period) -> list[LoggedSearch]:
    """The latest *limit* unfiltered searches of *period* that still have their query text, oldest first.

    The latest, not the first: a cutover check is about today's traffic.
    """
    audit = SecurityAuditLog
    stmt = (
        select(SearchImpression, audit.details["query"].astext)
        .join(
            audit,
            and_(
                audit.event_id == SearchImpression.id,
                audit.event_type == AuditEvent.SEARCH_QUERY.value,
                # The period bounds prune the audit partitions; the per-row bounds keep each lookup a
                # short range of ix_security_audit_event_type_created (event_id has no index).
                audit.created_at >= period.since - _AUDIT_SLACK,
                audit.created_at < period.until + _AUDIT_SLACK,
                audit.created_at.between(
                    SearchImpression.occurred_at - _AUDIT_SLACK, SearchImpression.occurred_at + _AUDIT_SLACK
                ),
            ),
        )
        .where(
            SearchImpression.occurred_at >= period.since,
            SearchImpression.occurred_at < period.until,
            SearchImpression.user_id.is_not(None),
            # Only the filter names are stored, so a filtered search cannot be run again as it was.
            func.cardinality(SearchImpression.filters) == 0,
        )
        .order_by(SearchImpression.occurred_at.desc())
        .limit(period.limit)
    )
    if period.channel:
        stmt = stmt.where(SearchImpression.channel == period.channel)
    if period.actor_kind:
        stmt = stmt.where(SearchImpression.actor_kind == period.actor_kind)
    rows = (await session.execute(stmt)).all()
    return [_logged(row, query) for row, query in reversed(rows) if query]


@dataclass(frozen=True, slots=True)
class _Read:
    session_id: int
    at: datetime
    refs: tuple[str, ...]


async def _reads(session: AsyncSession, searches: Sequence[LoggedSearch], window: timedelta) -> list[_Read]:
    """The issue and wiki page reads of the searches' agent sessions, from the first search to the last + *window*."""
    session_ids = {s.agent_session_id for s in searches if s.agent_session_id is not None}
    start = min(s.occurred_at for s in searches)
    end = max(s.occurred_at for s in searches) + window
    audit = SecurityAuditLog
    rows = (
        await session.execute(
            select(
                audit.agent_session_id,
                audit.created_at,
                audit.issue_ids,
                audit.project_id,
                audit.details["slug"].astext.label("slug"),
            )
            .where(
                audit.agent_session_id.in_(session_ids),
                audit.event_type.in_(_READ_EVENTS),
                audit.created_at >= start,
                audit.created_at <= end,
            )
            .order_by(audit.created_at)
        )
    ).all()
    pages = await _wiki_page_ids(session, {(r.project_id, r.slug) for r in rows if r.slug and r.project_id})
    reads = []
    for row in rows:
        refs = [f"issue:{issue_id}" for issue_id in row.issue_ids or ()]
        page_id = pages.get((row.project_id, row.slug))
        if page_id is not None:
            refs.append(f"wiki:{page_id}")
        if refs:
            reads.append(_Read(row.agent_session_id, row.created_at, tuple(refs)))
    return reads


async def _wiki_page_ids(session: AsyncSession, pairs: set[tuple[int, str]]) -> dict[tuple[int, str], int]:
    """The page id of each (project id, slug) read, by today's slugs."""
    if not pairs:
        return {}
    rows = (
        await session.execute(
            select(Wiki.project_id, WikiPage.slug, WikiPage.id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(tuple_(Wiki.project_id, WikiPage.slug).in_(list(pairs)))
        )
    ).all()
    return {(row.project_id, row.slug): row.id for row in rows}


async def add_agent_opens(session: AsyncSession, searches: Sequence[LoggedSearch], window: timedelta) -> int:
    """Add to the agent searches the reads that followed them within *window*; how many opens were added."""
    agent_searches = [s for s in searches if s.agent_session_id is not None]
    if not agent_searches:
        return 0
    by_session: dict[int, list[LoggedSearch]] = defaultdict(list)
    for search in sorted(agent_searches, key=lambda s: s.occurred_at):
        by_session[search.agent_session_id or 0].append(search)
    added = 0
    for read in await _reads(session, agent_searches, window):
        for ref in read.refs:
            credited = _credited(by_session[read.session_id], read.at, ref, window)
            if credited is not None and ref not in credited.opened:
                credited.opened.add(ref)
                added += 1
    return added


def _credited(searches: list[LoggedSearch], at: datetime, ref: str, window: timedelta) -> LoggedSearch | None:
    """The latest search before *at*, within *window*, that returned *ref*."""
    for search in reversed(searches):
        if search.occurred_at > at:
            continue
        if at - search.occurred_at > window:
            return None
        if ref in search.results:
            return search
    return None
