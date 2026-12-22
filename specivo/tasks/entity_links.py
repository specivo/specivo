"""Celery task that keeps the entity link graph in step with content.

Tasks:
- rebuild_entity_links: rebuild the stored links of the given sources.
- rebuild_link_graph_task: rebuild every stored link of a project or the instance.
- queue_link_graph_backfill (beat, hourly): queue a full rebuild of every
  project never fully indexed (``projects.links_rebuilt_at IS NULL``).
"""

from __future__ import annotations

import logging

from specivo.core.constants import CELERY_MAX_RETRIES, CELERY_RETRY_DELAY_LINK_GRAPH
from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import raise_named, run_async

logger = logging.getLogger(__name__)

_BACKFILL_LOCK_KEY = "specivo:queue_link_graph_backfill"
_BACKFILL_LOCK_TIMEOUT = 300  # seconds; a tick scans pending key changes (one commit per key) and queues tasks


@celery_app.task(bind=True, max_retries=CELERY_MAX_RETRIES, default_retry_delay=CELERY_RETRY_DELAY_LINK_GRAPH)
def rebuild_entity_links(self, sources: list[list]) -> None:
    """Rebuild the stored links of each ``[source_type, id]`` in *sources* from its committed text.

    Queued by ``entity_link_index`` after a commit. Idempotent, so a retry or
    a duplicate message only redoes the same work. Each source is rebuilt in
    a transaction of its own: one that fails is logged and retried with the
    task, without undoing the others.
    """
    keys = [(str(source_type), int(source_id)) for source_type, source_id in sources]
    try:
        failed = run_async(_rebuild_async(keys))
    except Exception as exc:
        logger.warning("Failed to rebuild links of %d source(s): %s", len(keys), exc)
        raise self.retry(exc=exc) from exc
    if failed:
        raise self.retry(
            args=[[list(key) for key in failed]],
            exc=RuntimeError(f"Could not rebuild links of {len(failed)} source(s)"),
        )


async def _rebuild_async(keys: list[tuple[str, int]]) -> list[tuple[str, int]]:
    from specivo.services import acting_principal
    from specivo.services.entity_link_service import EntityLinkService
    from specivo.tasks._async import task_session

    service = EntityLinkService()
    # Queued after somebody's commit, but nobody starts the rebuild itself: autonomous.
    with acting_principal.autonomous():
        async with task_session() as session:
            sources = await service.expand_keys(session, keys)
            failures = await service.rebuild_sources(session, sources, commit_each=True)
            failed = [key for key, _reason in failures]
            failed += await _match_glossary(session, [key for key in sources if key not in failed])
    logger.info("Rebuilt links of %d source(s), %d failed", len(sources), len(failures))
    return failed


async def _match_glossary(session, sources: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Match the issues and pages among *sources* against their projects' glossaries; the ones that failed."""
    from specivo.services.glossary_matching import match_items

    items = [key for key in sources if key[0] in ("issue", "wiki_page")]
    if not items:
        return []
    try:
        await match_items(session, items)
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - the links are rebuilt; the task retries the matching
        await session.rollback()
        logger.warning("Could not match the glossary terms of %d source(s): %s", len(items), describe_error(exc))
        return items
    return []


@celery_app.task(bind=True)
def rebuild_link_graph_task(
    self,
    project_id: int | None = None,
    triggered_by: str | None = None,
    backfill: bool = False,
    restart: bool = False,
    force: bool = False,
    requested_by_id: int | None = None,
):
    """Rebuild every stored link of a project (or the instance), reporting progress.

    Dispatched by the settings page, and by the backfill task (*backfill*
    true), after taking the Redis run lock under this task's id; see
    ``link_graph_admin_service`` for the locking. Returns the summary it
    stores as the last result, or ``{"status": "skipped"}`` when another run
    (or an import) holds the project's advisory lock, or when a backfill
    finds the project already rebuilt.

    Resumes a rebuild of the scope that did not finish unless *restart*, and
    skips sources unchanged since their links were built unless *force*
    (``link_graph_admin_service.run_full_rebuild``).
    """

    async def progress(processed: int, total: int) -> None:
        self.update_state(state="PROGRESS", meta={"processed": processed, "total": total})

    return run_async(
        _full_rebuild_async(
            self.request.id,
            project_id,
            triggered_by,
            progress,
            backfill=backfill,
            restart=restart,
            force=force,
            requested_by_id=requested_by_id,
        )
    )


@celery_app.task
def queue_link_graph_backfill() -> list[int]:
    """Queue a full link graph rebuild for every project never fully indexed (beat, hourly).

    Covers upgraded instances and restored dumps. One small query on
    ``projects`` per tick when there is nothing to do.
    """
    queued: list[int] = run_async(_queue_backfill_async())
    return queued


async def _queue_backfill_async() -> list[int]:
    from specivo.services.link_graph_admin_service import queue_backfill_rebuilds
    from specivo.tasks._async import task_session

    async with beat_lock(_BACKFILL_LOCK_KEY, _BACKFILL_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Link graph backfill skipped: another worker holds the lock")
            return []
        async with task_session() as session:
            return await queue_backfill_rebuilds(session)


async def _full_rebuild_async(
    task_id: str | None,
    project_id: int | None,
    triggered_by: str | None,
    progress,
    *,
    backfill: bool = False,
    restart: bool = False,
    force: bool = False,
    requested_by_id: int | None = None,
) -> dict:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings
    from specivo.core.error_text import describe_error
    from specivo.core.locks import LockLostError, LockUnavailableError, TokenLock, try_advisory_lock
    from specivo.core.redis import get_redis
    from specivo.core.utils import utcnow
    from specivo.services.link_graph_admin_service import (
        LINK_REBUILD_LOCK_NAMESPACE,
        LINK_REBUILD_LOCK_TTL,
        is_rebuilt,
        rebuild_lock_key,
        run_full_rebuild,
        store_last_result,
    )

    lock = TokenLock(await get_redis(), rebuild_lock_key(project_id))
    token = task_id or ""
    # Errors from this engine reach logs and job rows: keep row content out of their messages.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with try_advisory_lock(engine, LINK_REBUILD_LOCK_NAMESPACE, project_id or 0) as acquired:
            if not acquired:
                # A redelivered message (same id, so the same Redis token) or
                # an import holds the scope: leave its lock alone.
                logger.info("Link graph rebuild of project %s already running; nothing to do", project_id)
                return {"status": "skipped"}
            if backfill and project_id is not None:
                async with factory() as session:
                    done = await is_rebuilt(session, project_id)
                if done:
                    # A rebuild started from settings got there first.
                    await lock.release(token)
                    return {"status": "skipped"}

            async def report(processed: int, total: int) -> None:
                await progress(processed, total)
                try:
                    held = await lock.hold(token, LINK_REBUILD_LOCK_TTL)
                except LockUnavailableError:
                    # Nobody can take it while Redis is away (dispatch fails
                    # closed); it is taken again on the next batch.
                    logger.warning("Could not reach Redis to hold %s; carrying on", lock.key)
                    held = True
                if not held:
                    # Another rebuild holds this scope's run lock now: stop
                    # rather than carry on unguarded (each batch is committed
                    # with the cursor, so what was rebuilt stays rebuilt).
                    raise LockLostError(f"The run lock {lock.key} was taken over")

            try:
                return await run_full_rebuild(
                    factory,
                    project_id,
                    triggered_by=triggered_by,
                    progress=report,
                    restart=restart,
                    force=force,
                    task_id=task_id,
                    requested_by_id=requested_by_id,
                )
            except Exception as exc:
                logger.error("Link graph rebuild failed (project_id=%s): %s", project_id, describe_error(exc))
                logger.debug("Link graph rebuild failure", exc_info=True)
                async with factory() as session:
                    await store_last_result(
                        session,
                        project_id,
                        {
                            "status": "failed",
                            "error": describe_error(exc),
                            "finished_at": utcnow().isoformat(),
                            "triggered_by": triggered_by,
                        },
                    )
                    await session.commit()
                raise_named(exc)
            finally:
                await lock.release(token)
    finally:
        await engine.dispose()
