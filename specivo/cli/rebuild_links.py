"""Rebuild the entity link graph: the links written in every issue, comment and wiki page.

Each source's stored links are replaced with the links its text holds now, and
links written before their target existed are resolved. Projects never fully
rebuilt (after an upgrade or a restored dump) are rebuilt by the hourly
backfill task when a Celery worker and beat run; run this by hand when they do
not, or whenever the graph is suspected stale, for example after queued
rebuilds were lost with a dead broker. A finished run stamps
``projects.links_rebuilt_at`` like a rebuild started from settings. Safe to
re-run: the result depends only on the text.

Work is committed in batches, each with the run's cursor, so an interrupted
run (Ctrl-C, a lost connection) resumes after its last committed batch when
started again; ``--restart`` starts from the first source instead. Sources
whose text has not changed since their links were built are skipped unless
a target may have changed (``entity_link_digest.sources_to_rebuild``);
``--force`` rebuilds them all.

Exit status: 0 on success, 1 when some sources could not be rebuilt or the run failed.

Usage:
    python -m specivo.cli.rebuild_links                 # whole instance
    python -m specivo.cli.rebuild_links --project ACME  # one project
    python -m specivo.cli.rebuild_links --restart --force
    # or via Makefile:
    make rebuild-links
    make rebuild-links PROJECT=ACME ARGS=--force
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid

logger = logging.getLogger("specivo.cli.rebuild_links")


async def _main(project_key: str | None, restart: bool = False, force: bool = False) -> int:
    from specivo.cli._job_engine import job_engine

    async with job_engine() as (engine, factory):
        return await _rebuild(engine, factory, project_key, restart=restart, force=force)


async def _rebuild(engine, factory, project_key: str | None, *, restart: bool, force: bool) -> int:
    from specivo.core.locks import try_advisory_lock
    from specivo.services.link_graph_admin_service import LINK_REBUILD_LOCK_NAMESPACE, run_full_rebuild
    from specivo.services.project_service import ProjectService

    project_id: int | None = None
    if project_key:
        async with factory() as session:
            project_id = (await ProjectService().get_by_key(session, project_key.upper())).id
    logger.info("Rebuilding links for %s...", f"project {project_key.upper()}" if project_key else "the whole instance")

    async def progress(processed: int, total: int) -> None:
        logger.info("  %d / %d sources", processed, total)

    # The lock a rebuild started from project settings takes: one run per scope.
    async with try_advisory_lock(engine, LINK_REBUILD_LOCK_NAMESPACE, project_id or 0) as acquired:
        if not acquired:
            logger.error("A link graph rebuild is already running for this scope.")
            return 1
        summary = await run_full_rebuild(
            factory,
            project_id,
            triggered_by="command line",
            progress=progress,
            restart=restart,
            force=force,
            # Its own id, as a worker's: two runs never pass for the same one.
            task_id=f"cli-{uuid.uuid4()}",
        )
    for error in summary["errors"]:
        logger.error("  %s", error)
    logger.info(
        "Done: %d sources (%d rebuilt, %d unchanged and skipped%s), %d failed, %d links (%d unresolved), in %.1fs.",
        summary["sources"],
        summary["rebuilt"],
        summary["skipped"],
        ", resumed" if summary["resumed"] else "",
        summary["failed"],
        summary["edges"],
        summary["unresolved"],
        summary["duration_seconds"],
    )
    return 1 if summary["failed"] else 0


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description="Rebuild the links stored for issues, comments and wiki pages.")
    parser.add_argument("--project", help="Project key to rebuild (default: whole instance).")
    parser.add_argument(
        "--restart", action="store_true", help="Start from the first source instead of resuming an unfinished run."
    )
    parser.add_argument(
        "--force", action="store_true", help="Rebuild every source, also those whose text is unchanged."
    )
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_main(args.project, args.restart, args.force)))
    except Exception as exc:  # pragma: no cover  # noqa: BLE001 - CLI boundary: report and exit non-zero
        from specivo.core.error_text import describe_error

        logger.error("Rebuilding links failed: %s", describe_error(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
