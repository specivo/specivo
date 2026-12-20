"""FTS reindex — rebuild stored search vectors after a language change.

Re-fires the per-table ``*_search_vector_update`` triggers (installed by
migration 0025) by touching the source column, in id-range batches committed
one by one, so no transaction outlives a batch and an interrupted run resumes
where it stopped. Scoped to one project or the whole instance.

Used by the admin/project reindex Celery task and the ``reindex_fts`` CLI.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.task_limits import raise_if_soft_limit_reached
from specivo.services import maintenance_jobs as jobs

logger = logging.getLogger(__name__)

# (key, table, touch_col, project_scope_sql) — project_scope_sql restricts the
# batch to a single project when :project_id is provided.
_TARGETS = [
    ("issues", "issues", "subject", "project_id = :project_id"),
    (
        "wiki_contents",
        "wiki_contents",
        "text",
        "page_id IN (SELECT wp.id FROM wiki_pages wp JOIN wikis w ON w.id = wp.wiki_id "
        "WHERE w.project_id = :project_id)",
    ),
    (
        "search_chunks",
        "search_chunks",
        "content",
        "source_id IN (SELECT id FROM search_sources WHERE project_id = :project_id)",
    ),
]

ProgressCb = Callable[[dict[str, int]], Awaitable[None] | None]

#: Rows re-tokenised per committed batch: a fraction of a second of trigger work each.
FTS_REINDEX_BATCH = 1000


async def reindex_fts(
    session: AsyncSession,
    *,
    project_id: int | None = None,
    batch_size: int = FTS_REINDEX_BATCH,
    progress_cb: ProgressCb | None = None,
    restart: bool = False,
    task_id: str | None = None,
    requested_by_id: int | None = None,
) -> dict[str, int]:
    """Rebuild ``search_vector`` for issues, wiki_contents and search_chunks.

    Touches the trigger source column in ascending-id batches and commits each
    batch on its own, with the job's cursor (``maintenance_jobs``, job
    ``fts_reindex``, scope ``instance`` or ``project:<id>``) in the same
    transaction. A run that stops resumes after its last committed batch when
    started again, unless *restart* is given or a search language changed
    since it began (the rows done would carry the old language): then it
    starts over. When ``project_id`` is given, only that project's rows are
    rebuilt. Returns a dict of per-target row counts (plus ``total``, their
    sum). ``progress_cb`` is invoked after each batch with the running counts
    and ``estimated_total``, the rows the run expects to touch.
    """
    run = await jobs.start(
        session,
        jobs.JOB_FTS_REINDEX,
        jobs.project_scope(project_id),
        params={"languages": await language_fingerprint(session, project_id)},
        restart=restart,
        task_id=task_id,
        total=lambda: _expected_rows(session, project_id),
        requested=jobs.Requested(by_id=requested_by_id),
    )
    await session.commit()
    counts: dict[str, int] = {key: int(run.stats.get(key, 0)) for key, _, _, _ in _TARGETS}

    try:
        for target in _remaining_targets(run.cursor):
            await _reindex_target(session, run, target, project_id, batch_size, counts, progress_cb)
    except jobs.STOPPED as exc:
        await jobs.record_failure(session, run, exc)
        raise
    await jobs.finish(session, run)
    await session.commit()

    counts["total"] = sum(v for k, v in counts.items() if k != "total")
    logger.info("FTS reindex complete (project_id=%s): %s", project_id, counts)
    return counts


def _remaining_targets(cursor: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """The targets still to do: from the cursor's one on, or all of them."""
    keys = [key for key, _, _, _ in _TARGETS]
    first = keys.index(cursor["target"]) if cursor.get("target") in keys else 0
    return _TARGETS[first:]


async def _reindex_target(
    session: AsyncSession,
    run: jobs.JobRun,
    target: tuple[str, str, str, str],
    project_id: int | None,
    batch_size: int,
    counts: dict[str, int],
    progress_cb: ProgressCb | None,
) -> None:
    """Touch the target's rows after the cursor, a committed batch at a time."""
    key, table, touch_col, scope_sql = target
    where = scope_sql if project_id is not None else "TRUE"
    last_id = int(run.cursor.get("last_id", 0)) if run.cursor.get("target") == key else 0
    stmt = text(
        f"""
        UPDATE {table} SET {touch_col} = {touch_col}
        WHERE id IN (
            SELECT id FROM {table}
            WHERE id > :last_id AND ({where})
            ORDER BY id
            LIMIT :batch_size
        )
        RETURNING id
        """  # noqa: S608
    )
    while True:
        raise_if_soft_limit_reached()  # past the task's soft limit: stop between batches, the last one committed
        params: dict[str, object] = {"last_id": last_id, "batch_size": batch_size}
        if project_id is not None:
            params["project_id"] = project_id
        rows = (await session.execute(stmt, params)).scalars().all()
        if not rows:
            return
        last_id = max(rows)
        counts[key] += len(rows)
        await jobs.advance(session, run, {"target": key, "last_id": last_id}, len(rows), dict(counts))
        await session.commit()
        if progress_cb is not None:
            report = {**counts, "total": sum(counts.values()), "estimated_total": run.total or 0}
            result = progress_cb(report)
            if result is not None:
                await result


async def _expected_rows(session: AsyncSession, project_id: int | None) -> tuple[int | None, bool]:
    """Rows a run touches: the planner's estimate for the instance, a count for one project."""
    if project_id is None:
        return sum([await jobs.estimate_rows(session, table) for _, table, _, _ in _TARGETS]), True
    total = 0
    for _, table, _, scope_sql in _TARGETS:
        stmt = text(f"SELECT count(*) FROM {table} WHERE {scope_sql}")  # noqa: S608 - our own table names
        total += int(await session.scalar(stmt, {"project_id": project_id}) or 0)
    return total, False


async def language_fingerprint(session: AsyncSession, project_id: int | None) -> str:
    """A digest of the search languages that decide the scope's vectors: the instance default and project choices."""
    default = await session.scalar(text("SELECT value FROM settings WHERE key = 'search_fts_language'"))
    stmt = "SELECT string_agg(id || ':' || coalesce(fts_language, ''), ',' ORDER BY id) FROM projects"
    params: dict[str, object] = {}
    if project_id is not None:
        stmt += " WHERE id = :project_id"
        params["project_id"] = project_id
    choices = await session.scalar(text(stmt), params)
    return hashlib.sha256(f"{default}|{choices}".encode()).hexdigest()[:16]
