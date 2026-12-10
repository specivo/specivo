"""Mark past agent-logged time entries from the security audit log.

Time entries written before they recorded their source are all ``manual``,
also the ones agents logged with ``specivo_log_time`` or a ``specivo_timer``
stop under a person's account. This command finds the MCP audit row each such
entry was written with and, where the match is unambiguous, sets the entry's
source to ``mcp`` with the agent session and API key of the call. Hours,
dates, comments and authors are never changed and nothing is deleted. See
``specivo.services.time_entry_backfill`` for the matching rules.

The default is a dry run: it reads in a read-only transaction and prints
counts only (examined, matched, ambiguous, details disagree, without audit
row). ``--apply`` writes, one batch per transaction. Safe to re-run: marked
entries are no longer ``manual`` and are not looked at again.

Exit status: 0 on success, 1 when the run failed or another ``--apply`` run holds the lock.

Usage:
    python -m specivo.cli.backfill_time_entry_source                  # dry run, all entries
    python -m specivo.cli.backfill_time_entry_source --apply          # mark the matched entries
    python -m specivo.cli.backfill_time_entry_source --since 2026-11-01 --until 2026-11-27
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import date

from specivo.core.lock_namespaces import LockNamespace
from specivo.services.time_entry_backfill import DEFAULT_BATCH_SIZE, BackfillCounts

logger = logging.getLogger("specivo.cli.backfill_time_entry_source")

#: Advisory lock namespace: one ``--apply`` run per instance (dry runs take no lock).
BACKFILL_LOCK_NAMESPACE = int(LockNamespace.TIME_ENTRY_SOURCE_BACKFILL)


def summary_lines(counts: BackfillCounts, *, apply: bool) -> list[str]:
    """The report a run prints: counts only."""
    lines = [
        f"Examined:            {counts.examined}",
        f"Matched:             {counts.matched}",
        f"Ambiguous (skipped): {counts.ambiguous}",
        f"Details disagree:    {counts.disagreeing}",
        f"Without audit row:   {counts.without_audit_row}",
    ]
    if apply:
        lines.append(f"Marked as mcp:       {counts.marked}")
    else:
        lines.append("Dry run: nothing was changed. Run again with --apply to mark the matched entries.")
    return lines


async def _main(*, apply: bool, since: date | None, until: date | None, batch_size: int) -> int:
    from specivo.core.database import get_engine, get_session_factory
    from specivo.core.locks import try_advisory_lock
    from specivo.services.time_entry_backfill import backfill_time_entry_sources

    async def progress(counts: BackfillCounts) -> None:
        logger.info("  %d entries examined, %d matched", counts.examined, counts.matched)

    logger.info("%s time entries...", "Marking" if apply else "Dry run over")
    factory = get_session_factory()
    if not apply:
        counts = await backfill_time_entry_sources(
            factory, since=since, until=until, batch_size=batch_size, progress=progress
        )
    else:
        async with try_advisory_lock(get_engine(), BACKFILL_LOCK_NAMESPACE, 0) as acquired:
            if not acquired:
                logger.error("Another --apply run of this command is in progress.")
                return 1
            counts = await backfill_time_entry_sources(
                factory, apply=True, since=since, until=until, batch_size=batch_size, progress=progress
            )
    for line in summary_lines(counts, apply=apply):
        logger.info(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mark past agent-logged time entries (source mcp) from the security audit log."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Only count (the default).")
    mode.add_argument("--apply", action="store_true", help="Mark the matched entries.")
    parser.add_argument("--since", type=date.fromisoformat, help="First creation date to examine (UTC, YYYY-MM-DD).")
    parser.add_argument("--until", type=date.fromisoformat, help="Last creation date to examine (UTC, YYYY-MM-DD).")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Audit rows per transaction.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    if args.batch_size < 1:
        logger.error("--batch-size must be at least 1")
        sys.exit(2)
    if args.since and args.until and args.since > args.until:
        logger.error("--since is after --until")
        sys.exit(2)
    try:
        sys.exit(asyncio.run(_main(apply=args.apply, since=args.since, until=args.until, batch_size=args.batch_size)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The backfill failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
