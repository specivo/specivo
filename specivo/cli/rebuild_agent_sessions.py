"""Build the agent sessions read model from stored usage entries, work activity and connection windows.

Agent sessions, their subagents and their issue links are built live and
after each ingest, but data stored before the read model existed has no rows.
This command builds them without anyone re-sending data: it adds the one issue
mark each old connection window kept, rebuilds every client session of the
usage entries and of the windows that declare one, gives every unmatched agent
window its "connection only" row, and rebuilds rows written by an older
version of the code. See ``specivo.services.agent_work_session_backfill``.

The application start queues the same backfill as a Celery task when the
stored version marker is behind; run this by hand when no worker runs, or
whenever the read model is suspected stale.

The default is a dry run: it reads in read-only transactions and prints counts
only. ``--apply`` writes, committing each client session and window on its
own. A full run (no ``--user``, no ``--since``) stores its position after each
batch and continues from there when started again (``--restart`` starts over);
when it finishes it sets the version marker. Safe to re-run: a rebuild that
finds nothing to change writes nothing.

Exit status: 0 on success, 1 when some rebuilds failed (twice) or the run
failed, 75 when another writing run (this command or the task) holds the lock.

Usage:
    python -m specivo.cli.rebuild_agent_sessions                       # dry run, counts only
    python -m specivo.cli.rebuild_agent_sessions --apply               # build everything
    python -m specivo.cli.rebuild_agent_sessions --apply --user alex   # one account
    python -m specivo.cli.rebuild_agent_sessions --apply --since 2026-11-01
    # or via Makefile:
    make rebuild-agent-sessions ARGS='--apply'
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import date

from specivo.services.agent_work_session_backfill import DEFAULT_BATCH_SIZE, BackfillCounts

logger = logging.getLogger("specivo.cli.rebuild_agent_sessions")

#: Exit status when another writing run holds the lock (EX_TEMPFAIL: try again later).
EXIT_BUSY = 75


def summary_lines(counts: BackfillCounts, *, apply: bool) -> list[str]:
    """The report a run prints: counts only."""
    if not apply:
        return [
            f"Window marks to add:              {counts.marks}",
            f"Client sessions:                  {counts.sessions}",
            f"  of them without a row yet:      {counts.sessions_without_row}",
            f"Windows that need their row:      {counts.windows}",
            f"Rows of an older version:         {counts.stale}",
            "Dry run: nothing was changed. Run again with --apply to build the rows.",
        ]
    lines = [
        f"Window marks added:               {counts.marks}",
        f"Client sessions rebuilt:          {counts.sessions}",
        f"Windows rebuilt:                  {counts.windows}",
        f"Older rows rebuilt:               {counts.stale}",
        f"Failed (skipped):                 {counts.failed}",
        f"Rows written:                     {counts.rows_written}",
        f"Seconds:                          {counts.seconds:.1f}",
    ]
    if not counts.finished:
        lines.append("Stopped before the end: run again to continue.")
    return lines


async def _resolve_user(login: str) -> int | None:
    from sqlalchemy import func, select

    from specivo.core.database import get_session_factory
    from specivo.models.user import User

    async with get_session_factory()() as session:
        return await session.scalar(select(User.id).where(func.lower(User.login) == login.lower()))


async def _main(*, apply: bool, login: str | None, since: date | None, batch_size: int, restart: bool) -> int:
    from specivo.core.database import get_engine, get_session_factory
    from specivo.services.agent_work_session_backfill import backfill
    from specivo.services.agent_work_session_rebuilds import wait_for_hand_offs
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    user_id: int | None = None
    if login:
        user_id = await _resolve_user(login)
        if user_id is None:
            logger.error("No account with login %r.", login)
            return 1

    async def progress(phase: str, counts: BackfillCounts) -> None:
        logger.info(
            "  %s: %d marks, %d client sessions, %d windows, %d older rows, %d rows written, %.1fs",
            phase,
            counts.marks,
            counts.sessions,
            counts.windows,
            counts.stale,
            counts.rows_written,
            counts.seconds,
        )

    factory = get_session_factory()
    if not apply:
        if restart:
            logger.warning("--restart only matters with --apply.")
        logger.info("Dry run over the agent sessions sources...")
        counts = await backfill(factory, user_id=user_id, since=since, batch_size=batch_size)
    else:
        if restart and (user_id is not None or since is not None):
            logger.warning("--restart is ignored: a run limited by --user or --since keeps no position.")
        logger.info("Building the agent sessions read model...")
        try:
            result = await AgentWorkSessionService().backfill(
                factory,
                get_engine(),
                batch=batch_size,
                user_id=user_id,
                since=since,
                restart=restart,
                progress=progress,
            )
        finally:
            # Rebuilds of other client sessions a match change queued: hand them to the broker before exiting.
            wait_for_hand_offs()
        if result is None:
            logger.error("Another backfill of the agent sessions (this command or the task) is in progress.")
            return EXIT_BUSY
        counts = result
    for line in summary_lines(counts, apply=apply):
        logger.info(line)
    return 1 if counts.failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build agent sessions, their subagents and issue links from stored usage and connection data."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Only count (the default).")
    mode.add_argument("--apply", action="store_true", help="Build the rows.")
    parser.add_argument("--user", metavar="LOGIN", help="Only this account's sessions.")
    parser.add_argument("--since", type=date.fromisoformat, help="Only data from this date on (UTC, YYYY-MM-DD).")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Sessions or windows per batch.")
    parser.add_argument("--restart", action="store_true", help="Ignore the stored position of a full run.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    if args.batch_size < 1:
        logger.error("--batch-size must be at least 1")
        sys.exit(2)
    try:
        sys.exit(
            asyncio.run(
                _main(
                    apply=args.apply,
                    login=args.user,
                    since=args.since,
                    batch_size=args.batch_size,
                    restart=args.restart,
                )
            )
        )
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The backfill failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
