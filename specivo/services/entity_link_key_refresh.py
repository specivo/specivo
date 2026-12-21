"""Re-resolve bracket links after a project key appears, changes or goes away.

A key change (project create, rename, delete) only writes one
``ProjectKeyRefreshRequest`` row in its own transaction and, once that
commits, queues the link graph backfill task. The backfill task
(``apply_key_refresh_requests``) then looks for saved text that mentions the
key, marks those projects (``projects.links_key_refresh_at``) and deletes the
request; the same tick queues a forced rebuild of each marked project.

The text scan runs over every issue description, comment and latest wiki
version, so it stays out of the request that changed the key and takes no
row locks there. The one exception is a deleted project: the links stored
into it are dropped with it (foreign key cascade), so the projects holding
them are marked in the delete's transaction, from the indexed link rows.

A refresh rebuild that keeps failing is retried ``KEY_REFRESH_MAX_ATTEMPTS``
times, then the project counts as indexed again with the failure kept in the
run summary (``link_graph_admin_service.run_full_rebuild``).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.error_text import describe_error
from specivo.models.entity_link import KIND_WIKI_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project, ProjectKeyRefreshRequest
from specivo.models.wiki import Wiki, WikiContent, WikiPage

logger = logging.getLogger(__name__)

#: Failed refresh rebuilds of a project before the refresh is given up.
KEY_REFRESH_MAX_ATTEMPTS = 3

#: Requests the backfill task looks up per tick; the rest wait for the next one.
KEY_REFRESH_REQUEST_BATCH = 100


def _dispatch_backfill(_keys: list[str]) -> None:
    """Queue the backfill task once after a commit that changed keys; the hourly beat catches up on failure."""
    try:
        from specivo.tasks.entity_links import queue_link_graph_backfill

        queue_link_graph_backfill.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the write
        logger.warning("Could not queue the link graph backfill after a key change: %s", describe_error(exc))


_backfill_after_commit: AfterCommitQueue[str] = AfterCommitQueue("specivo.link_key_refresh", _dispatch_backfill)


async def request_key_refresh(session: AsyncSession, project_id: int, key: str, *, deleted: bool = False) -> None:
    """Record that *key* of *project_id* appeared, changed or (*deleted*) went away.

    Cheap: one insert, plus for a deleted project one indexed update of the
    projects whose stored links point into it. The backfill task is queued
    after the commit.
    """
    session.add(ProjectKeyRefreshRequest(key=key, project_id=project_id))
    if deleted:
        # Includes links written with any of the deleting project's retired keys.
        sources = select(EntityLink.source_project_id).where(
            EntityLink.target_project_id == project_id,
            EntityLink.kind == KIND_WIKI_LINK,
            EntityLink.source_project_id != project_id,
        )
        await _mark(session, sources)
    _backfill_after_commit.append(session, key)


async def _mark(session: AsyncSession, project_ids) -> None:
    await session.execute(
        update(Project)
        .where(Project.id.in_(project_ids))
        .values(
            links_key_refresh_at=func.clock_timestamp(), links_key_refresh_attempts=0, updated_at=Project.updated_at
        )
        .execution_options(synchronize_session=False)
    )


def _mentioning_projects(key: str):
    """Projects with saved text holding ``[[KEY:`` (any case, spaces allowed): candidate scopes only.

    The rebuild still parses Markdown and applies the usual visibility rules
    when readers see the result.
    """
    prefix = rf"\[\[[[:space:]]*{re.escape(key)}[[:space:]]*:"
    latest_body = (
        select(WikiContent.text)
        .where(WikiContent.page_id == WikiPage.id)
        .order_by(WikiContent.version.desc())
        .limit(1)
        .scalar_subquery()
    )
    wiki = select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.deleted_at.is_(None))
    sources = [
        select(Issue.project_id).where(Issue.description.regexp_match(prefix, flags="i")),
        select(Issue.project_id)
        .join(Journal, Journal.issue_id == Issue.id)
        .where(Journal.notes.regexp_match(prefix, flags="i")),
        wiki.join(Journal, Journal.wiki_page_id == WikiPage.id).where(Journal.notes.regexp_match(prefix, flags="i")),
        wiki.where(latest_body.regexp_match(prefix, flags="i")),
    ]
    return sources[0].union(*sources[1:])


async def apply_key_refresh_requests(session: AsyncSession, limit: int = KEY_REFRESH_REQUEST_BATCH) -> int:
    """Mark the projects mentioning each pending key, delete those requests and commit; return how many."""
    rows = (
        await session.execute(
            select(ProjectKeyRefreshRequest.id, ProjectKeyRefreshRequest.key)
            .order_by(ProjectKeyRefreshRequest.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    if not rows:
        return 0
    for key in sorted({key for _id, key in rows}):
        await _mark(session, _mentioning_projects(key))
    await session.execute(delete(ProjectKeyRefreshRequest).where(ProjectKeyRefreshRequest.id.in_([r.id for r in rows])))
    await session.commit()
    return len(rows)


async def note_failed_refresh(session: AsyncSession, project_id: int, key_refresh: datetime) -> bool:
    """Count a failed refresh rebuild of *project_id*; whether the refresh is now given up.

    Counts only while the refresh the run started with is still the pending
    one: a newer key change starts its own count.
    """
    attempts = await session.scalar(
        update(Project)
        .where(Project.id == project_id, Project.links_key_refresh_at == key_refresh)
        .values(links_key_refresh_attempts=Project.links_key_refresh_attempts + 1, updated_at=Project.updated_at)
        .returning(Project.links_key_refresh_attempts)
        .execution_options(synchronize_session=False)
    )
    return attempts is not None and attempts >= KEY_REFRESH_MAX_ATTEMPTS
