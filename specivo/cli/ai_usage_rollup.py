"""Check the daily AI usage rollup against the entries, and rebuild it.

``ai_usage_daily`` is kept in step with ``ai_usage_entries`` by triggers
(migration 0149), so it never needs this in normal operation. The check is
for peace of mind after a restore or a manual change to the database: it
compares every key and sum and lists a few that differ. ``--rebuild``
replaces the rollup with the sums of the entries in one transaction; writes
to the entries wait until it commits (reads go on). Both read every counted
entry: about a few seconds per million entries.

Exit status: 0 when the rollup matches (or was rebuilt), 1 when it differs or
the run failed.

Usage:
    python -m specivo.cli.ai_usage_rollup             # check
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


async def _main(*, rebuild: bool) -> int:
    from specivo.core.database import get_session_factory
    from specivo.services.ai_usage_rollup import rebuild_rollup, rollup_drift

    async with get_session_factory()() as session:
        if rebuild:
            rows = await rebuild_rollup(session)
            await session.commit()
            logger.info("Rebuilt the rollup: %d rows.", rows)
            return 0
        count, sample = await rollup_drift(session)
    if not count:
        logger.info("The rollup matches the entries.")
        return 0
    logger.info("Keys that differ: %d. A few of them:", count)
    for row in sample:
        logger.info("  %s", row)
    logger.info("Run again with --rebuild to rebuild the rollup from the entries.")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check the daily AI usage rollup against the entries, or rebuild it.")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild the rollup from the entries.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        sys.exit(asyncio.run(_main(rebuild=args.rebuild)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The run failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
