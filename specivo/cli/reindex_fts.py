"""Rebuild full-text-search vectors after an analyzer-language change.

Re-fires the per-table search-vector triggers so existing rows are re-tokenised
with the current (per-project or instance-default) FTS language. Safe to re-run.

Work is committed in batches, each with the run's cursor, so the command can
be stopped (Ctrl-C, a lost connection) and run again: it resumes after the
last committed batch, unless ``--restart`` is given or a search language
changed in between, which start over. It takes the same locks as a reindex
started from the settings page, so it refuses to run alongside one.

Exit status: 0 on success, 1 when the run failed or another reindex holds the scope.

Usage:
    python -m specivo.cli.reindex_fts                 # whole instance
    python -m specivo.cli.reindex_fts --project ACME  # one project
    python -m specivo.cli.reindex_fts --restart       # start over instead of resuming
    # or via Makefile:
    make reindex-fts
    make reindex-fts PROJECT=ACME
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
import uuid

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)


def _log_progress(counts: dict[str, int]) -> None:
    estimate = counts.get("estimated_total") or 0
    logger.info(
        "  issues=%s wiki=%s chunks=%s (%s of ~%s)",
        counts.get("issues", 0),
        counts.get("wiki_contents", 0),
        counts.get("search_chunks", 0),
        counts.get("total", 0),
        estimate,
    )


async def _reindex(project_key: str | None, restart: bool) -> int:
    from specivo.cli._job_engine import job_engine

    async with job_engine() as (engine, factory):
        return await _reindex_with(engine, factory, project_key, restart)


async def _reindex_with(engine, factory, project_key: str | None, restart: bool) -> int:
    from specivo.core.locks import try_advisory_locks
    from specivo.services.project_service import ProjectService
    from specivo.services.search_reindex_service import reindex_fts
    from specivo.tasks.search import fts_advisory_keys

    project_id: int | None = None
    if project_key:
        async with factory() as session:
            project = await ProjectService().get_by_key(session, project_key.upper())
        project_id = project.id
        logger.info("Reindexing FTS for project %s (id=%s)...", project.key, project_id)
    else:
        logger.info("Reindexing FTS for the whole instance...")

    batches = 0

    def progress(counts: dict[str, int]) -> None:
        nonlocal batches
        batches += 1
        if batches % 20 == 1:
            _log_progress(counts)

    async with try_advisory_locks(engine, fts_advisory_keys(project_id)) as acquired:
        if not acquired:
            logger.error("Another FTS reindex is running for this scope (or the whole instance).")
            return 1
        start = time.monotonic()
        async with factory() as session:
            counts = await reindex_fts(
                session,
                project_id=project_id,
                progress_cb=progress,
                restart=restart,
                # Its own id, as a worker's: two runs never pass for the same one.
                task_id=f"cli-{uuid.uuid4()}",
            )
    _log_progress(counts)
    logger.info("Done in %.1fs.", time.monotonic() - start)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Rebuild FTS search vectors.")
    parser.add_argument("--project", help="Project key to reindex (default: whole instance).")
    parser.add_argument(
        "--restart", action="store_true", help="Start from the first row instead of resuming an unfinished run."
    )
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_reindex(args.project, args.restart)))
    except Exception as exc:  # pragma: no cover  # noqa: BLE001 - CLI boundary: report and exit non-zero
        from specivo.core.error_text import describe_error

        logger.error("Reindex failed: %s", describe_error(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
