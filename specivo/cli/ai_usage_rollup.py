"""Check the daily AI usage rollup against the entries, fold its pending deltas, or rebuild it.

The triggers on ``ai_usage_entries`` (migration 0149) append every write's
sums to ``ai_usage_daily_delta``; a beat task folds them into
``ai_usage_daily`` every minute, and the reports read both together. None of
this needs an operator in normal operation.

- The check (default) compares the rollup plus its pending deltas with the
  entries, key by key, and lists a few that differ: for peace of mind after
  a restore or a manual change to the database.
- ``--compact`` folds the pending deltas now (what the beat task does).
- ``--rebuild`` replaces the rollup and the deltas with the sums of the
  entries in one transaction. Writes to the entries wait until it commits
  (reads go on). It waits at most 30 seconds for transactions that are
  writing entries to end, then stops with nothing changed; run it again
  when they are done.

The check and the rebuild read every counted entry: a few seconds per
million entries.

Exit status: 0 when the rollup matches (or was compacted or rebuilt), 1 when
it differs or the run failed, 2 when the rebuild could not take its locks.

Usage:
    python -m specivo.cli.ai_usage_rollup             # check
    python -m specivo.cli.ai_usage_rollup --compact
    python -m specivo.cli.ai_usage_rollup --rebuild
    # or via Makefile:
    make ai-usage-rollup ARGS='--rebuild'
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

logger = logging.getLogger("specivo.cli.ai_usage_rollup")

EXIT_BUSY = 2


async def _main(*, rebuild: bool, compact: bool) -> int:
    from specivo.core.database import get_session_factory
    from specivo.services.ai_usage_rollup import (
        RollupBusyError,
        compact_rollup,
        pending_deltas,
        rebuild_rollup,
        rollup_drift,
    )

    async with get_session_factory()() as session:
        if rebuild:
            try:
                rows = await rebuild_rollup(session)
            except RollupBusyError as exc:
                await session.rollback()
                logger.error("Nothing rebuilt: %s. Try again when they are done.", exc)
                return EXIT_BUSY
            await session.commit()
            logger.info("Rebuilt the rollup: %d rows.", rows)
            return 0
        if compact:
            done = await compact_rollup(session)
            await session.commit()
            if done is None:
                logger.info("Another compaction is running; nothing to do.")
            else:
                logger.info("Folded %d deltas into %d keys (%d keys emptied).", done.moved, done.keys, done.deleted)
            return 0
        count, sample = await rollup_drift(session)
        pending = await pending_deltas(session)
    if not count:
        logger.info("The rollup matches the entries (%d deltas pending compaction).", pending)
        return 0
    logger.info("Keys that differ: %d. A few of them:", count)
    for row in sample:
        logger.info("  %s", row)
    logger.info("Run again with --rebuild to rebuild the rollup from the entries.")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check the daily AI usage rollup against the entries, fold its pending deltas, or rebuild it."
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--rebuild", action="store_true", help="Rebuild the rollup from the entries.")
    action.add_argument("--compact", action="store_true", help="Fold the pending deltas into the rollup now.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        sys.exit(asyncio.run(_main(rebuild=args.rebuild, compact=args.compact)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The run failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
