"""Give stored unattended usage the one issue its session created.

Since the ingest learned the rule in ``specivo.services.unattended_attribution``,
a usage record of an unattended agent session (a cron job) that marked no
issue and created exactly one lands on that issue. Entries stored before keep
their project without an issue, and the reporter does not send them again
while their totals stay the same. This command applies the same rule to them:
a reporter entry with a project and no issue, not moved by a person, gets the
issue when it is in the entry's project and the usage may still be logged
there. Its client session is rebuilt in the same transaction, so the issue's
Agents tab lists it. Each change is audited (``ai_usage_updated_by_other``).

Exit status: 0 on success, 1 when some entries failed (they are left as they
were; run the command again).

The default is a dry run that only counts. ``--apply`` writes, one entry per
transaction. Safe to re-run: an entry that has an issue is no longer looked at.

Usage:
    python -m specivo.cli.attribute_unattended_usage                    # dry run
    python -m specivo.cli.attribute_unattended_usage --apply
    python -m specivo.cli.attribute_unattended_usage --apply --since 2026-11-01
    # or via Makefile:
    make attribute-unattended-usage ARGS='--apply'
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import date

logger = logging.getLogger("specivo.cli.attribute_unattended_usage")


async def _main(*, apply: bool, since: date | None) -> int:
    from specivo.core.database import get_session_factory
    from specivo.services.unattended_attribution import backfill_unattended_entries

    counts = await backfill_unattended_entries(get_session_factory(), apply=apply, since=since)
    logger.info("Entries looked at:   %d", counts.candidates)
    logger.info("%s %d", "Attributed:         " if apply else "Would attribute:    ", counts.attributed)
    logger.info("Left as they are:    %d", counts.skipped)
    if counts.failed:
        logger.info("Failed (unchanged):  %d", counts.failed)
    if not apply:
        logger.info("Dry run: nothing was changed. Run again with --apply to write.")
    return 1 if counts.failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Give stored unattended AI usage the one issue its agent session created."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="Only count (the default).")
    mode.add_argument("--apply", action="store_true", help="Write the changes.")
    parser.add_argument("--since", type=date.fromisoformat, help="Only entries from this UTC day on (YYYY-MM-DD).")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        sys.exit(asyncio.run(_main(apply=args.apply, since=args.since)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The run failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
