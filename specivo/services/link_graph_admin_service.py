"""Operating the link graph: full rebuilds and the figures shown in project settings.

A full rebuild re-reads every text source (issue descriptions, comments, live
wiki pages) of a project, or of the whole instance, and re-resolves what can
be resolved. It runs as one Celery task (``rebuild_link_graph_task``) and is
guarded twice, so only one runs per scope:

* the request takes a Redis lock (``TokenLock``, ``SET NX EX``) holding the
  task id before queueing, and answers 409 when it is held; the task refreshes
  it after each batch and releases it at the end (compare-and-delete), and a
  crashed worker's lock expires after ``LINK_REBUILD_LOCK_TTL``;
* the task takes ``pg_try_advisory_lock(LINK_REBUILD_LOCK_NAMESPACE, scope)``
  on a connection it keeps open, and does nothing when it is held: a
  redelivered or retried message, or an import rebuilding the same project
  (which takes the same key as a transaction lock).

The sources are read by keyset pages (``LINK_SCAN_PAGE`` ids of one type,
``WHERE id > :last ORDER BY id``), so no list of every source id is held in
memory. A page's sources whose text is unchanged since their links were built
are skipped (``entity_link_digest``; ``force`` rebuilds them anyway); the rest
are rebuilt ``LINK_REBUILD_BATCH`` per transaction, each committed with the
run's cursor (``maintenance_jobs``, job ``link_rebuild``). A run that stops
resumes from that cursor when started again (``restart`` starts over). A batch
holds the locks of its sources for well under a second; the queued
per-source rebuilds that saves trigger meanwhile take a source's own lock
before reading its text, so whichever runs last reads the latest text. A
source that fails inside a batch is retried in a transaction of its own.

A run that gets through every source stamps ``projects.links_rebuilt_at``
(every project for an instance-wide run). A project where it is ``NULL`` was
never fully indexed (an upgraded instance, a restored dump), and the hourly
``queue_link_graph_backfill`` task queues a rebuild for it
(``queue_backfill_rebuilds``).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from bisect import bisect_right
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, exists, false, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.core.lock_namespaces import LockNamespace
from specivo.core.sql_ids import id_in, id_not_in
from specivo.core.task_limits import raise_if_soft_limit_reached
from specivo.models.attachment import Attachment
from specivo.models.entity_link import SOURCE_ISSUE, SOURCE_JOURNAL, SOURCE_TYPES, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.maintenance_job import MaintenanceJob
from specivo.models.project import EnabledModule, Project
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import maintenance_jobs as jobs
from specivo.services.api_key_scope import is_global_admin
from specivo.services.entity_link_key_refresh import (
    KEY_REFRESH_MAX_ATTEMPTS,
    KeyRefresh,
    apply_key_refresh_requests,
    claim_key_refresh,
)

logger = logging.getLogger(__name__)

#: First key of the advisory lock a full rebuild (and an import) takes; the second is the project id, 0 = instance.
LINK_REBUILD_LOCK_NAMESPACE = int(LockNamespace.LINK_REBUILD)
#: Seconds the Redis run lock lives without a refresh; the task refreshes it after every batch.
LINK_REBUILD_LOCK_TTL = 300
#: Source ids read per keyset page: checked for changes together, then the progress is reported
#: and the run lock refreshed.
LINK_SCAN_PAGE = 1000
#: Sources rebuilt per committed transaction: their source and project locks are held until it commits,
#: so it stays well under a second.
LINK_REBUILD_BATCH = 100
#: Failures listed in a run's summary.
LINK_REBUILD_ERRORS_KEPT = 10
#: Unresolved targets listed in the stats.
STATS_TOP_UNRESOLVED = 5
#: ``triggered_by`` of a rebuild the backfill task queued.
BACKFILL_TRIGGER = "automatic backfill"
#: Seconds the per-project "backfill queued" marker lives: no second backfill
#: rebuild is queued for the project meanwhile. Long enough to cover a queue
#: backlog; if the run fails, the project is queued again once it expires.
LINK_BACKFILL_MARKER_TTL = 6 * 3600
#: Projects queued per backfill tick at most; the rest wait for the next tick.
LINK_BACKFILL_BATCH = 50

_UNRESOLVED = and_(
    EntityLink.target_issue_id.is_(None),
    EntityLink.target_wiki_page_id.is_(None),
    EntityLink.target_attachment_id.is_(None),
)


def _wiki_target_has_wiki() -> Any:
    """Keep a wiki page target only while its project has the wiki module on.

    A missing page in a project whose wiki is switched off is not reported to
    anyone, admins included; a target naming no known project is kept.
    """
    from specivo.services.permission_service import Permission, permission_module

    return or_(
        EntityLink.target_type != "wiki_page",
        EntityLink.target_project_id.is_(None),
        exists().where(
            EnabledModule.project_id == EntityLink.target_project_id,
            EnabledModule.name == permission_module(Permission.VIEW_WIKI),
        ),
    )


def rebuild_lock_key(project_id: int | None) -> str:
    """Redis key of the run lock for a project, or the instance."""
    return "linkgraph:rebuild:all" if project_id is None else f"linkgraph:rebuild:{project_id}"


def backfill_marker_key(project_id: int) -> str:
    """Redis key set while a backfill rebuild of the project is queued or running."""
    return f"linkgraph:backfill:{project_id}"


def last_result_key(project_id: int | None) -> str:
    """Settings key holding the summary of the last full rebuild."""
    base = "link_graph_rebuild_last_result"
    return base if project_id is None else f"{base}:project:{project_id}"


def _source_page(source_type: str, project_id: int | None, after: int, limit: int | None) -> Select[Any]:
    """The next *limit* ids of a source type in the scope after *after* (keyset paging)."""
    if source_type == SOURCE_ISSUE:
        stmt = select(Issue.id).where(Issue.id > after)
        if project_id is not None:
            stmt = stmt.where(Issue.project_id == project_id)
        return stmt.order_by(Issue.id).limit(limit)
    if source_type == SOURCE_JOURNAL:
        stmt = select(Journal.id).where(Journal.id > after, Journal.notes.is_not(None), Journal.notes != "")
        if project_id is not None:
            stmt = stmt.where(Journal.project_id == project_id)
        return stmt.order_by(Journal.id).limit(limit)
    stmt = select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id)
    stmt = stmt.where(WikiPage.id > after, WikiPage.deleted_at.is_(None))
    if project_id is not None:
        stmt = stmt.where(Wiki.project_id == project_id)
    return stmt.order_by(WikiPage.id).limit(limit)


async def _expected_sources(session: AsyncSession, project_id: int | None) -> tuple[int | None, bool]:
    """Sources a run visits: the planner's estimate for the instance (every journal counted), a count for a project."""
    if project_id is None:
        return sum([await jobs.estimate_rows(session, table) for table in ("issues", "journals", "wiki_pages")]), True
    total = 0
    for source_type in SOURCE_TYPES:
        page = _source_page(source_type, project_id, 0, None).order_by(None).subquery()
        total += int(await session.scalar(select(func.count()).select_from(page)) or 0)
    return total, False


async def run_full_rebuild(
    factory: async_sessionmaker[AsyncSession],
    project_id: int | None,
    *,
    triggered_by: str | None = None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    restart: bool = False,
    force: bool = False,
    task_id: str | None = None,
    requested_by_id: int | None = None,
) -> dict[str, Any]:
    """Rebuild the scope's sources batch by batch; return the summary it stores.

    Sources whose text is unchanged since their links were built are skipped
    (``entity_link_digest``) unless *force*. A run that did not finish resumes
    from its cursor (``maintenance_jobs``, job ``link_rebuild``) unless
    *restart*. *progress* is awaited after each batch with
    ``(processed, total)``, the total an estimate for the instance; the task
    reports it and refreshes its run lock there. The caller holds the run's
    locks; this only does the work and writes the last result.
    """
    from specivo.core.utils import utcnow
    from specivo.services import acting_principal

    started = time.monotonic()
    async with factory() as session:
        key_refresh = None if project_id is None else await claim_key_refresh(session, project_id)
        refreshing = key_refresh is not None and not key_refresh.abandoned
        params: dict[str, Any] = {"force": force}
        if key_refresh is not None and refreshing:
            params["key_refresh"] = key_refresh.requested_at.isoformat()
        run = await jobs.start(
            session,
            jobs.JOB_LINK_REBUILD,
            jobs.project_scope(project_id),
            params=params,
            restart=restart,
            task_id=task_id,
            total=lambda: _expected_sources(session, project_id),
            requested=jobs.Requested(by_id=requested_by_id, force=force),
        )
        await session.commit()
        started_at = await session.scalar(select(MaintenanceJob.started_at).where(_job_row(run)))
    # Started from settings, the backfill or the command line, the rebuild is
    # autonomous: a rule it runs acts for nobody (text links name their author).
    try:
        with acting_principal.autonomous():
            await _rebuild_in_batches(factory, run, project_id, progress, force=force or refreshing)
    except jobs.STOPPED as exc:
        await jobs.record_failure(factory, run, exc)
        raise

    async with factory() as session:
        # Links into the project itself: the summary is shown to anyone who
        # manages it, who may not see the projects other links point into.
        inside = None if project_id is None else EntityLink.target_project_id == project_id
        stats = await edge_counts(session, project_id, inside)
        summary: dict[str, Any] = {
            "status": "success" if not run.stats.get("failed") else "partial",
            "started_at": started_at.isoformat() if started_at is not None else utcnow().isoformat(),
            "finished_at": utcnow().isoformat(),
            "duration_seconds": round(time.monotonic() - started, 1),
            "triggered_by": triggered_by,
            "sources": run.processed,
            "rebuilt": int(run.stats.get("rebuilt", 0)),
            "skipped": int(run.stats.get("skipped", 0)),
            "resumed": run.resumed,
            "failed": int(run.stats.get("failed", 0)),
            "errors": list(run.stats.get("errors", [])),
            "edges": stats["total"],
            "unresolved": stats["unresolved"],
        }
        # Every source was read (failures are in the summary), so the project
        # counts as indexed and the backfill task leaves it alone, unless a
        # key refresh failed and has retries left.
        if _settle_key_refresh(project_id, key_refresh, summary):
            stamp = key_refresh.requested_at if key_refresh is not None and refreshing else None
            await mark_rebuilt(session, project_id, stamp)
        logger.info("Link graph rebuild of project %s: %s", project_id, summary)
        await store_last_result(session, project_id, summary)
        await jobs.finish(session, run)
        await session.commit()
    return summary


def _job_row(run: jobs.JobRun) -> Any:
    return and_(MaintenanceJob.job == run.job, MaintenanceJob.scope == run.scope)


async def _rebuild_in_batches(
    factory: async_sessionmaker[AsyncSession],
    run: jobs.JobRun,
    project_id: int | None,
    progress: Callable[[int, int], Awaitable[None]] | None,
    *,
    force: bool,
) -> None:
    """Walk the scope's sources type by type, a keyset page at a time, from the run's cursor on."""
    from specivo.services.entity_link_service import EntityLinkService

    if run.cursor.get("retry_ids"):
        await _retry_alone(factory, EntityLinkService(), run)
    phases = list(SOURCE_TYPES)
    first = phases.index(run.cursor["phase"]) if run.cursor.get("phase") in phases else 0
    for source_type in phases[first:]:
        after = int(run.cursor.get("last_id", 0)) if run.cursor.get("phase") == source_type else 0
        while True:
            async with factory() as session:
                ids = list(
                    (await session.execute(_source_page(source_type, project_id, after, LINK_SCAN_PAGE))).scalars()
                )
                await session.commit()
            if not ids:
                break
            await _rebuild_page(factory, run, source_type, ids, progress, force=force)
            after = ids[-1]


async def _rebuild_page(
    factory: async_sessionmaker[AsyncSession],
    run: jobs.JobRun,
    source_type: str,
    ids: list[int],
    progress: Callable[[int, int], Awaitable[None]] | None,
    *,
    force: bool,
) -> None:
    """Rebuild the sources of a page that need it, ``LINK_REBUILD_BATCH`` per transaction, moving the cursor with each.

    *progress* runs after every batch: it also keeps the run lock alive, so a
    page of slow sources cannot outlast the lock.

    A source that fails inside a batch (a lock timeout, a deadlock with a
    queued per-source rebuild) is tried again on its own once the batch is
    committed, and counted as failed only if that fails too.
    """
    from specivo.services.entity_link_digest import sources_to_rebuild
    from specivo.services.entity_link_index import defer_entity_links
    from specivo.services.entity_link_service import EntityLinkService

    service = EntityLinkService()
    async with factory() as session:
        todo = list(ids) if force else await sources_to_rebuild(session, source_type, ids)
        await session.commit()
    batches = [todo[i : i + LINK_REBUILD_BATCH] for i in range(0, len(todo), LINK_REBUILD_BATCH)] or [[]]
    counted = 0
    for number, batch in enumerate(batches):
        raise_if_soft_limit_reached()  # past the task's soft limit: stop between batches, the last one committed
        # The last batch also covers the unchanged sources after it, up to the end of the page.
        last_id = ids[-1] if number == len(batches) - 1 else batch[-1]
        upto = bisect_right(ids, last_id)
        async with factory() as session:
            defer_entity_links(session)
            failed = await service.rebuild_sources(session, [(source_type, i) for i in batch], source_dated=True)
            stats = _add_counts(run.stats, rebuilt=len(batch) - len(failed), skipped=upto - counted - len(batch))
            cursor: dict[str, Any] = {"phase": source_type, "last_id": last_id}
            if failed:
                cursor["retry_ids"] = [key[1] for key, _reason in failed]
            await jobs.advance(session, run, cursor, upto - counted, stats)
            await session.commit()
        counted = upto
        if failed:
            await _retry_alone(factory, service, run)
        if progress is not None:
            await progress(run.processed, max(run.total or 0, run.processed))


async def _retry_alone(factory: async_sessionmaker[AsyncSession], service: Any, run: jobs.JobRun) -> None:
    """Retry the checkpoint's failed sources one transaction at a time."""
    from specivo.services.entity_link_index import defer_entity_links

    cursor = dict(run.cursor)
    source_type = str(cursor["phase"])
    retry_ids: list[int] = cursor.pop("retry_ids")
    for number, source_id in enumerate(retry_ids, start=1):
        raise_if_soft_limit_reached()
        async with factory() as session:
            defer_entity_links(session)
            failures = await service.rebuild_sources(session, [(source_type, source_id)], source_dated=True)
            stats = _retry_stats(run.stats, failures)
            pending = retry_ids[number:]
            checkpoint = {**cursor, "retry_ids": pending} if pending else cursor
            await jobs.advance(session, run, checkpoint, 0, stats)
            await session.commit()


def _retry_stats(stats: dict[str, Any], failures: list[tuple[tuple[str, int], str]]) -> dict[str, Any]:
    """Record the result of retrying one source."""
    if not failures:
        return _add_counts(stats, rebuilt=1)
    errors = [*stats.get("errors", []), *(f"{t} {i}: {reason}"[:300] for (t, i), reason in failures)]
    updated = _add_counts(stats, failed=1)
    updated["errors"] = errors[:LINK_REBUILD_ERRORS_KEPT]
    return updated


def _add_counts(stats: dict[str, Any], **counts: int) -> dict[str, Any]:
    merged = dict(stats)
    for key, value in counts.items():
        merged[key] = int(merged.get(key, 0)) + value
    return merged


def _settle_key_refresh(project_id: int | None, key_refresh: KeyRefresh | None, summary: dict[str, Any]) -> bool:
    """Whether the run may stamp the project; a key refresh that ends with a failure is noted in *summary*."""
    failed = bool(summary["failed"])
    if key_refresh is None or not key_refresh.gives_up(failed):
        return key_refresh is None or not failed
    summary["key_refresh_abandoned_after"] = KEY_REFRESH_MAX_ATTEMPTS
    logger.warning(
        "Link graph key refresh of project %s gave up after %d failed rebuilds", project_id, KEY_REFRESH_MAX_ATTEMPTS
    )
    return True


async def mark_rebuilt(session: AsyncSession, project_id: int | None, key_refresh: datetime | None = None) -> None:
    """Stamp the scope, leaving any refresh this run did not process pending."""
    stmt = (
        update(Project)
        .where(Project.links_key_refresh_at.is_not_distinct_from(key_refresh))
        .values(links_rebuilt_at=func.now(), links_key_refresh_at=None, links_key_refresh_attempts=0)
    )
    if project_id is not None:
        stmt = stmt.where(Project.id == project_id)
    await session.execute(stmt.execution_options(synchronize_session=False))


_UNINDEXED = or_(Project.links_rebuilt_at.is_(None), Project.links_key_refresh_at.is_not(None))


async def is_rebuilt(session: AsyncSession, project_id: int) -> bool:
    """Whether there is no full rebuild waiting for the project."""
    return bool(await session.scalar(select(~_UNINDEXED).where(Project.id == project_id)))


async def unindexed_project_ids(session: AsyncSession, limit: int = LINK_BACKFILL_BATCH) -> list[int]:
    """Projects waiting for a full rebuild, oldest first."""
    stmt = select(Project.id).where(_UNINDEXED).order_by(Project.id).limit(limit)
    return list(await session.scalars(stmt))


def _task_state(task_id: str) -> str:
    """Celery state of the task holding a run lock (a finished one's lock is stale)."""
    from celery.result import AsyncResult

    from specivo.tasks import celery_app

    return str(AsyncResult(task_id, app=celery_app).state)


async def queue_backfill_rebuilds(session: AsyncSession) -> list[int]:
    """Queue a full rebuild of every project waiting for one; return the ids queued.

    Pending project key changes are looked up first
    (``entity_link_key_refresh.apply_key_refresh_requests``), so the projects
    whose text mentions a changed key are queued in the same tick.

    A project is skipped while its backfill marker (``backfill_marker_key``,
    ``SET NX`` with ``LINK_BACKFILL_MARKER_TTL``) is set, i.e. a backfill
    rebuild is already queued or running, and while its run lock is held, i.e.
    a rebuild started from settings is running (that one stamps the project
    when it ends). The task takes the run lock under its own id first, as a
    rebuild started from settings does, so the settings card shows it running.
    Raises ``LockUnavailableError`` when Redis cannot be asked.
    """
    from specivo.core.locks import TokenLock, acquire_run_lock
    from specivo.core.redis import get_redis
    from specivo.tasks.entity_links import rebuild_link_graph_task

    try:
        await apply_key_refresh_requests(session)
    except Exception:  # a failed scan must not stop the other projects' backfill
        await session.rollback()
        logger.exception("Could not look up the pending project key changes; retrying next tick")
    redis = await get_redis()
    queued: list[int] = []
    for project_id in await unindexed_project_ids(session):
        task_id = str(uuid.uuid4())
        marker = backfill_marker_key(project_id)
        if not await redis.set(marker, task_id, nx=True, ex=LINK_BACKFILL_MARKER_TTL):
            continue
        lock = TokenLock(redis, rebuild_lock_key(project_id))
        if not await acquire_run_lock(lock, task_id, LINK_REBUILD_LOCK_TTL, _task_state):
            # A rebuild started from settings is running; look again next tick.
            await redis.delete(marker)
            continue
        try:
            rebuild_link_graph_task.apply_async(args=[project_id, BACKFILL_TRIGGER, True], task_id=task_id)
        except Exception:
            await lock.release(task_id)
            await redis.delete(marker)
            logger.exception("Could not queue the link graph backfill of project %s", project_id)
            continue
        queued.append(project_id)
    if queued:
        logger.info("Queued link graph backfill for %d project(s): %s", len(queued), queued)
    return queued


async def store_last_result(session: AsyncSession, project_id: int | None, summary: dict[str, Any]) -> None:
    from specivo.services.settings_service import SettingsService

    await SettingsService().set_many(session, {last_result_key(project_id): json.dumps(summary)})


#: Figures of a run that depend on where its sources' links point, into projects
#: the viewer may not see (a target that changed makes a source rebuild, not skip):
#: shown to global admins only, and logged.
_ADMIN_ONLY_FIGURES = frozenset({"rebuilt", "skipped", "errors"})


def for_viewer(result: dict[str, Any] | None, user: User) -> dict[str, Any] | None:
    """A run's result or stats as *user* may see them: without the admin-only figures for others."""
    if result is None or is_global_admin(user):
        return result
    return {key: value for key, value in result.items() if key not in _ADMIN_ONLY_FIGURES}


def job_for_viewer(job: dict[str, Any] | None, user: User) -> dict[str, Any] | None:
    """A serialized link rebuild job (``maintenance_jobs.serialize``) as *user* may see it."""
    if job is None or is_global_admin(user):
        return job
    shown = jobs.for_viewer(job, user) or {}
    return {**shown, "stats": for_viewer(job.get("stats") or {}, user)}


async def last_result(session: AsyncSession, project_id: int | None) -> dict[str, Any] | None:
    from specivo.services.settings_service import SettingsService

    raw = await SettingsService().get(session, last_result_key(project_id))
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError, TypeError:
        return None
    return value if isinstance(value, dict) else None


async def lock_for_import(session: AsyncSession, project_ids: list[int]) -> None:
    """Wait until no full rebuild runs on these projects, and keep them from starting until the transaction ends."""
    for project_id in sorted(set(project_ids)):
        await session.execute(select(func.pg_advisory_xact_lock(LINK_REBUILD_LOCK_NAMESPACE, project_id)))


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def _scope(project_id: int | None) -> Any:
    return true() if project_id is None else EntityLink.source_project_id == project_id


async def visible_targets_clause(session: AsyncSession, user: User, project_id: int | None) -> Any:
    """Narrow the scope's links to those whose target project *user* could see.

    What is stored depends on what exists elsewhere: a key of an unknown
    project is never stored, and a link to an existing issue is resolved
    while one to a missing issue is not. So a count, or a list of unresolved
    refs, over links into a project the viewer cannot see would tell them
    which projects and issues exist there. Kept: links into the scope's own
    project; issue targets in projects where *user* may view issues, wiki
    targets where they may read the wiki, attachment filenames where either.
    An attachment named by id has no project and counts for global admins
    only. The own-wiki reading of a ``[[KEY:Page]]`` link counts only for a
    viewer who may not read ``KEY``'s wiki, as the page shows it
    (``own_reading_clause``). A global admin sees every project's targets
    but none in a wiki whose module is off: the graph hides those pages
    from admins too.
    """
    from specivo.services.api_key_scope import is_global_admin
    from specivo.services.permission_service import Permission, projects_granting

    own_reading = await own_reading_clause(session, user, project_id)
    if project_id is None:
        # Every link of the instance: ask about the projects (a small table), not every link's target.
        projects = list((await session.execute(select(Project))).scalars())
    else:
        target_ids = set(
            (
                await session.execute(
                    select(EntityLink.target_project_id)
                    .where(_scope(project_id), EntityLink.target_project_id.is_not(None))
                    .distinct()
                )
            ).scalars()
        )
        projects = list((await session.execute(select(Project).where(id_in(Project.id, target_ids)))).scalars())
    wiki_ok = await projects_granting(session, user, projects, Permission.VIEW_WIKI, module=True)
    if is_global_admin(user):
        return and_(
            own_reading,
            or_(EntityLink.target_type != "wiki_page", id_in(EntityLink.target_project_id, wiki_ok)),
        )
    issue_ok = await projects_granting(session, user, projects, Permission.VIEW_ISSUES)
    return and_(
        own_reading,
        or_(
            EntityLink.target_project_id == project_id if project_id is not None else false(),
            and_(EntityLink.target_type == "issue", id_in(EntityLink.target_project_id, issue_ok)),
            and_(EntityLink.target_type == "wiki_page", id_in(EntityLink.target_project_id, wiki_ok)),
            and_(EntityLink.target_type == "attachment", id_in(EntityLink.target_project_id, issue_ok | wiki_ok)),
        ),
    )


async def own_reading_clause(session: AsyncSession, user: User, project_id: int | None) -> Any:
    """Leave out the own-wiki readings of ``[[KEY:Page]]`` links whose ``KEY`` wiki *user* may read.

    Such a reader sees the link into ``KEY``'s wiki on the page; anyone else
    sees the own-wiki title, as when no project has the key
    (``entity_link_store.wiki_link_rows``).
    """
    from specivo.services.wiki_read_rule import readable_wiki_projects

    prefix_ids = {
        prefix_id
        for prefix_id in (
            await session.execute(
                select(EntityLink.prefix_project_id)
                .where(_scope(project_id), EntityLink.prefix_project_id.is_not(None))
                .distinct()
            )
        ).scalars()
        if prefix_id is not None
    }
    readable = await readable_wiki_projects(session, user, prefix_ids)
    return or_(EntityLink.prefix_project_id.is_(None), id_not_in(EntityLink.prefix_project_id, readable))


async def edge_counts(session: AsyncSession, project_id: int | None, targets: Any = None) -> dict[str, Any]:
    """Stored text links of the scope: total, unresolved, by kind, by source type, and the newest write.

    One ``GROUP BY`` over ``entity_links`` narrowed by the indexed
    ``source_project_id``, and by *targets* (``visible_targets_clause``)
    when given.
    """
    rows = (
        await session.execute(
            select(
                EntityLink.source_type,
                EntityLink.kind,
                func.count(),
                func.count().filter(_UNRESOLVED),
                func.max(EntityLink.created_at),
            )
            .where(_scope(project_id), true() if targets is None else targets)
            .group_by(EntityLink.source_type, EntityLink.kind)
        )
    ).all()
    by_kind: dict[str, int] = {}
    by_source: dict[str, int] = {"wiki_page": 0, "issue": 0, "journal": 0}
    total = unresolved = 0
    newest = None
    for source_type, kind, count, broken, latest in rows:
        by_kind[kind] = by_kind.get(kind, 0) + count
        by_source[source_type] = by_source.get(source_type, 0) + count
        total += count
        unresolved += broken
        if latest is not None and (newest is None or latest > newest):
            newest = latest
    return {
        "total": total,
        "unresolved": unresolved,
        "by_kind": by_kind,
        "by_source": by_source,
        "last_update": newest.isoformat() if newest is not None else None,
    }


async def structured_counts(session: AsyncSession, project_id: int | None) -> dict[str, int]:
    """Connections kept in their own tables, counted from the scope's side: relations, parents, attachments."""
    relations = select(func.count()).select_from(IssueRelation)
    parents = select(func.count()).select_from(Issue).where(Issue.parent_id.is_not(None))
    attachments = select(func.count()).select_from(Attachment)
    if project_id is not None:
        relations = relations.join(Issue, Issue.id == IssueRelation.issue_from_id).where(Issue.project_id == project_id)
        parents = parents.where(Issue.project_id == project_id)
        issue_ids = select(Issue.id).where(Issue.project_id == project_id)
        page_ids = select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project_id)
        attachments = attachments.where(
            or_(
                and_(Attachment.container_type == "Issue", Attachment.container_id.in_(issue_ids)),
                and_(Attachment.container_type == "WikiPage", Attachment.container_id.in_(page_ids)),
            )
        )
    else:
        attachments = attachments.where(Attachment.container_type.in_(("Issue", "WikiPage")))
    return {
        "relation": int(await session.scalar(relations) or 0),
        "parent": int(await session.scalar(parents) or 0),
        "attachment": int(await session.scalar(attachments) or 0),
    }


async def top_unresolved(
    session: AsyncSession, user: User, project_id: int | None, targets: Any = None
) -> list[dict[str, Any]]:
    """The most frequent unresolved targets, counted only over texts *user* may read.

    A target ref is raw text from its source, so a link written in an issue,
    comment or wiki page the viewer could not open is left out: an issue
    outside ``visible_issues_clause``, a private note for anyone but an
    admin (whose project-limited key reaches only its projects), a wiki page
    without ``view_wiki`` or in a project whose wiki module is off (admins
    included). A missing page of a project whose wiki is off is not listed
    either (``_wiki_target_has_wiki``). Only targets *targets* keeps are listed
    (``visible_targets_clause``), so the list never tells which issues or
    projects exist where the viewer cannot look.
    """
    from specivo.services.api_key_scope import admin_reaches, is_global_admin
    from specivo.services.issue_service import IssueService
    from specivo.services.permission_service import Permission, projects_granting

    issue_visibility = await IssueService().visible_issues_clause(session, user)
    projects = (
        (await session.execute(select(Project).where(true() if project_id is None else Project.id == project_id)))
        .scalars()
        .all()
    )
    wiki_projects = await projects_granting(session, user, projects, Permission.VIEW_WIKI, module=True)

    private_notes = is_global_admin(user) if project_id is None else admin_reaches(user, project_id)
    journal = Journal.__table__.alias("link_journal")
    page = WikiPage.__table__.alias("link_page")
    page_wiki = Wiki.__table__.alias("link_page_wiki")
    issue_branch = and_(
        or_(EntityLink.source_issue_id.is_not(None), journal.c.issue_id.is_not(None)),
        issue_visibility if issue_visibility is not None else true(),
    )
    wiki_branch = and_(
        or_(EntityLink.source_wiki_page_id.is_not(None), journal.c.wiki_page_id.is_not(None)),
        page.c.deleted_at.is_(None),
        id_in(page_wiki.c.project_id, wiki_projects),
    )
    stmt = (
        select(EntityLink.target_type, EntityLink.target_ref, EntityLink.kind, func.count().label("n"))
        .select_from(EntityLink)
        .outerjoin(journal, journal.c.id == EntityLink.source_journal_id)
        .outerjoin(Issue, Issue.id == func.coalesce(EntityLink.source_issue_id, journal.c.issue_id))
        .outerjoin(page, page.c.id == func.coalesce(EntityLink.source_wiki_page_id, journal.c.wiki_page_id))
        .outerjoin(page_wiki, page_wiki.c.id == page.c.wiki_id)
        .where(
            _scope(project_id),
            _UNRESOLVED,
            _wiki_target_has_wiki(),
            or_(issue_branch, wiki_branch),
            or_(journal.c.id.is_(None), journal.c.is_private.is_(False), true() if private_notes else false()),
            true() if targets is None else targets,
        )
        .group_by(EntityLink.target_type, EntityLink.target_ref, EntityLink.kind)
        .order_by(func.count().desc(), EntityLink.target_ref)
        .limit(STATS_TOP_UNRESOLVED)
    )
    return [
        {"target_type": target_type, "target_ref": ref, "kind": kind, "count": count}
        for target_type, ref, kind, count in await session.execute(stmt)
    ]


async def project_stats(session: AsyncSession, user: User, project_id: int | None) -> dict[str, Any]:
    """The figures of the "Link graph" card: stored text links, structured links, unresolved targets, last rebuild.

    Link counts and unresolved targets only cover links whose target project
    *user* could see (``visible_targets_clause``).

    "Sources indexed vs total" is not reported: a source without links stores
    no row, so an indexed source cannot be told from a missed one.
    """
    targets = await visible_targets_clause(session, user, project_id)
    edges = await edge_counts(session, project_id, targets)
    return {
        **edges,
        "structured": await structured_counts(session, project_id),
        "top_unresolved": await top_unresolved(session, user, project_id, targets),
        "last_rebuild": for_viewer(await last_result(session, project_id), user),
        "links_rebuilt_at": await _rebuilt_at(session, project_id),
    }


async def _rebuilt_at(session: AsyncSession, project_id: int | None) -> str | None:
    if project_id is None:
        return None
    stamp = await session.scalar(select(Project.links_rebuilt_at).where(Project.id == project_id))
    return stamp.isoformat() if stamp is not None else None
