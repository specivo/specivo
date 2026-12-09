"""Matching a whole project again after its glossary changed, and the dry-run count of a term.

- **Queue**: a glossary write calls :func:`queue_rematch`; when the
  outermost transaction commits, one ``rematch_glossary`` task is queued per
  project it changed (a rollback queues nothing). A dead broker never fails
  the write: the worker-start backfill catches up.
- **Run** (:func:`run_rematch`, from ``tasks/glossary.py``): one run per
  project at a time (a Redis lock). A request that finds the lock taken
  leaves a mark, and the run that holds the lock queues one more run when it
  finishes, so a change made during a run is never lost. A run purges the
  rule mentions of archived concepts and of sources that left the project,
  then matches every issue and live wiki page in batches of
  ``BATCH_SIZE``, each committed on its own. It is idempotent: a run that
  failed half way is simply run again.
- **Backfill** (:func:`stale_project_ids`): the projects whose glossary
  changed since their last complete run (or that never had one, or a
  matcher version ago), by the fingerprint each run stores in Redis.
- **Count** (:func:`count_matches`): how many issues and pages the reader may
  see a term would match, without storing anything.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, event, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.models.concept import EntityConcept
from specivo.models.issue import Issue
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.glossary_matcher import TermSpec, compile_terms, find_matches
from specivo.services.glossary_matching import (
    BATCH_SIZE,
    MatchSummary,
    forget_departed,
    invalidate,
    match_sources,
    project_items,
    purge_inactive,
    terms_fingerprint,
)
from specivo.services.glossary_text import fold_term, issue_text, page_text

if TYPE_CHECKING:
    from specivo.models.project import Project
    from specivo.models.user import User

logger = logging.getLogger(__name__)

#: ``session.info`` key: projects whose glossary the transaction changed.
_PENDING_KEY = "glossary_rematch_pending"
#: How long one run may hold its project's lock (a run of a large project reads about 20 MB of text).
RUN_LOCK_TTL = 3600
#: How long the fingerprint of the last complete run is kept.
_MATCHED_TTL = 90 * 86400


def run_lock_key(project_id: int) -> str:
    return f"specivo:glossary_rematch:{project_id}"


def again_key(project_id: int) -> str:
    """Set by a request that may have found the run lock taken: the holder runs once more."""
    return f"specivo:glossary_rematch_again:{project_id}"


def matched_key(project_id: int) -> str:
    return f"specivo:glossary_matched:{project_id}"


# ---------------------------------------------------------------------------
# Queueing after a commit
# ---------------------------------------------------------------------------


def queue_rematch(session: AsyncSession | Session, project_id: int) -> None:
    """Queue a rematch of *project_id* once the session's outermost transaction commits."""
    target = session.sync_session if isinstance(session, AsyncSession) else session
    pending: set[int] = target.info.setdefault(_PENDING_KEY, set())
    pending.add(int(project_id))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    pending: set[int] | None = session.info.pop(_PENDING_KEY, None)
    for project_id in sorted(pending or ()):
        dispatch_rematch(project_id)


@event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: Any) -> None:
    if previous_transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)


def dispatch_rematch(project_id: int) -> bool:
    """Queue ``rematch_glossary`` for *project_id*; never raises (the backfill catches up)."""
    invalidate(project_id)
    try:
        from specivo.tasks.glossary import rematch_glossary

        rematch_glossary.apply_async(args=[project_id], retry=False)
    except Exception as exc:  # a dead broker must not fail the write  # noqa: BLE001
        logger.warning("Could not queue a glossary rematch of project %d: %s", project_id, exc)
        return False
    return True


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------


async def rematch_project(session: AsyncSession, project_id: int, batch_size: int = BATCH_SIZE) -> MatchSummary:
    """Match every source of *project_id* again, committing each batch; see the module docstring."""
    summary = MatchSummary()
    summary.deleted += await purge_inactive(session, project_id)
    await session.commit()
    after = None
    while True:
        items = await project_items(session, project_id, after, batch_size)
        if not items:
            break
        summary.deleted += await forget_departed(session, items)
        summary.add(await match_sources(session, project_id, items))
        await session.commit()
        after = items[-1]
    return summary


async def run_rematch(session: AsyncSession, project_id: int) -> dict[str, Any]:
    """One locked run for *project_id*: ``{"status": "busy"}`` when another run holds the lock."""
    from specivo.core.locks import beat_lock
    from specivo.core.redis import get_redis

    redis = await get_redis()
    await redis.set(again_key(project_id), "1", ex=RUN_LOCK_TTL)
    async with beat_lock(run_lock_key(project_id), RUN_LOCK_TTL) as acquired:
        if not acquired:
            logger.info("Glossary rematch of project %d is already running; it runs again after", project_id)
            return {"status": "busy"}
        await redis.delete(again_key(project_id))
        fingerprint = await terms_fingerprint(session, project_id)
        summary = await rematch_project(session, project_id)
        await redis.set(matched_key(project_id), fingerprint, ex=_MATCHED_TTL)
    if await redis.getdel(again_key(project_id)):
        dispatch_rematch(project_id)
    return _summary(summary)


def _summary(summary: MatchSummary) -> dict[str, Any]:
    return {
        "status": "done",
        "sources": summary.sources,
        "inserted": summary.inserted,
        "updated": summary.updated,
        "deleted": summary.deleted,
    }


async def stale_project_ids(session: AsyncSession) -> list[int]:
    """Projects with curated concepts whose terms changed since their last complete run (see the module docstring)."""
    from specivo.core.redis import get_redis

    redis = await get_redis()
    ids = await session.scalars(
        select(EntityConcept.project_id).where(EntityConcept.curated_at.is_not(None)).distinct()
    )
    out: list[int] = []
    for project_id in sorted(ids):
        stored = await redis.get(matched_key(project_id))
        stored_text = stored.decode() if isinstance(stored, bytes) else stored
        if stored_text != await terms_fingerprint(session, project_id):
            out.append(project_id)
    return out


# ---------------------------------------------------------------------------
# Dry-run count
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MatchCount:
    """How many issues and wiki pages the reader may see a term matches."""

    issues: int
    wiki_pages: int

    @property
    def total(self) -> int:
        return self.issues + self.wiki_pages


def _needle(term: str) -> str:
    """The longest piece of *term* without spaces, folded: every text the term matches holds it (lower case)."""
    return max(fold_term(term).split(), key=len)


def _holds(column: Any, needle: str) -> Any:
    # The normal form is a keyword of ``normalize``, not a value.
    return func.strpos(func.lower(func.normalize(func.coalesce(column, ""), literal_column("NFKC"))), needle) > 0


async def _count(session: AsyncSession, stmt: Any, texts: Any, matches: Any) -> int:
    """Run *stmt* (id first) in keyset batches; count the rows whose text *matches*."""
    found = 0
    last = 0
    while True:
        rows = (await session.execute(stmt(last).limit(BATCH_SIZE))).all()
        found += sum(1 for row in rows if matches(texts(row)))
        if len(rows) < BATCH_SIZE:
            return found
        last = rows[-1][0]


async def count_matches(
    session: AsyncSession, reader: User, project: Project, term: str, *, match_case: bool = False
) -> MatchCount:
    """How many issues and live pages of *project* that *reader* may see *term* would match (nothing is stored)."""
    from sqlalchemy import or_

    from specivo.services.entity_link_nodes import HubReader
    from specivo.services.glossary_terms import prepare_term

    prepared = prepare_term(term, match_case=match_case, field="term")
    compiled = compile_terms([TermSpec(0, prepared.term, match_case)])
    needle = _needle(prepared.term)

    def matches(text: str) -> bool:
        return bool(find_matches(text, compiled))

    hubs = HubReader(session, reader)
    issues = pages = 0
    if await hubs.issues_readable(project.id):
        clause = await hubs.issue_clause()

        def issue_stmt(last: int) -> Any:
            stmt = (
                select(Issue.id, Issue.subject, Issue.description)
                .where(
                    Issue.project_id == project.id,
                    Issue.id > last,
                    or_(_holds(Issue.subject, needle), _holds(Issue.description, needle)),
                )
                .order_by(Issue.id)
            )
            return stmt.where(clause) if clause is not None else stmt

        issues = await _count(session, issue_stmt, lambda row: issue_text(row[1], row[2]), matches)
    if await hubs.wiki_readable(project.id):
        latest = (
            select(WikiContent.page_id, func.max(WikiContent.version).label("version"))
            .join(WikiPage, WikiPage.id == WikiContent.page_id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(Wiki.project_id == project.id)
            .group_by(WikiContent.page_id)
            .subquery()
        )

        def page_stmt(last: int) -> Any:
            return (
                select(WikiPage.id, WikiPage.title, WikiContent.text)
                .join(Wiki, Wiki.id == WikiPage.wiki_id)
                .outerjoin(latest, latest.c.page_id == WikiPage.id)
                .outerjoin(
                    WikiContent, and_(WikiContent.page_id == WikiPage.id, WikiContent.version == latest.c.version)
                )
                .where(
                    Wiki.project_id == project.id,
                    WikiPage.deleted_at.is_(None),
                    WikiPage.id > last,
                    or_(_holds(WikiPage.title, needle), _holds(WikiContent.text, needle)),
                )
                .order_by(WikiPage.id)
            )

        pages = await _count(session, page_stmt, lambda row: page_text(row[1], row[2]), matches)
    return MatchCount(issues=issues, wiki_pages=pages)
