"""Probe again every meeting recording whose metadata probe gave up or found ffprobe unavailable.

After fixing the cause on the host (installing ffprobe, fixing a mount,
starting the media worker), run this to reset those recordings to pending
and queue their probes: ``failed: gave_up`` and every ``unavailable``
reason, never another failure (see ``specivo.services.meeting_media_reprobe``).
The same as the **Probe again** button on the admin dashboard's Media
metadata card. At most one batch of probes is queued at once; the hourly
sweep queues the rest. Audited as ``meeting_media_reprobe_requested`` with no
user and ``cli``. Safe to run again: recordings already pending are left alone.

``--count`` only prints how many recordings are in scope and changes nothing.

Exit status: 0 on success, 1 when the run failed.

Usage:
    python -m specivo.cli.reprobe_media            # probe again
    python -m specivo.cli.reprobe_media --count    # how many, nothing changed
    # or via Makefile (inside the running api container):
    make reprobe-media
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

logger = logging.getLogger("specivo.cli.reprobe_media")


async def _main(*, count_only: bool) -> int:
    from specivo.core.database import get_session_factory
    from specivo.services.meeting_media_reprobe import ReprobeScope, count_bulk, request_reprobe

    async with get_session_factory()() as session:
        if count_only:
            logger.info("Recordings to probe again: %d. Nothing was changed.", await count_bulk(session))
            return 0
        result = await request_reprobe(session, ReprobeScope(), actor=None)
        await session.commit()
    if not result.count:
        logger.info("No recording needed a new probe.")
        return 0
    logger.info("Reset %d recordings to pending; queued %d probes now.", result.count, result.queued)
    if result.queued < result.count:
        logger.info("The hourly sweep queues the other %d.", result.count - result.queued)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Probe again the meeting recordings whose metadata probe gave up or found ffprobe unavailable."
    )
    parser.add_argument("--count", action="store_true", help="Only print how many recordings are in scope.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        sys.exit(asyncio.run(_main(count_only=args.count)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The run failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
