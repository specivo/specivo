"""Check the issue trees (the nested set behind sub-tasks) and repair them from ``parent_id``.

Each issue stores its tree (``root_id``) and its place in it (``lft``/``rgt``)
next to its parent. An older bug in moving a sub-task to the top level took
the moved issue's later siblings along into its new tree; migration 0152
repaired the trees it found. Run this for peace of mind after a restore or a
manual change to the database.

- The check (default) lists, per reason, the issues that disagree with their
  parent or their tree. It only reads.
- ``--fix`` renumbers the trees the check reports, keeping the order of
  sibling issues where it can be recovered. ``--all`` renumbers every tree. Issue writes wait until it
  commits (reads go on); ``updated_at`` and ``lock_version`` stay unchanged.
  Issues whose parent chain loops are left alone and listed.

Exit status: 0 when the trees are consistent (or were repaired), 1 when they
are not or the run failed.

Usage:
    python -m specivo.cli.issue_trees             # check
    python -m specivo.cli.issue_trees --fix
    python -m specivo.cli.issue_trees --fix --all
    # or via Makefile:
    make issue-trees ARGS='--fix'
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

logger = logging.getLogger("specivo.cli.issue_trees")

_SAMPLE = 20


async def _main(*, fix: bool, all_trees: bool) -> int:
    from specivo.core.database import get_session_factory
    from specivo.services.issue_tree_repair import check_trees, lock_issues, rebuild_trees

    async with get_session_factory()() as session:
        if fix:
            # Before the check, so no issue write lands between it and the rebuild.
            await lock_issues(session)
        found = await check_trees(session)
        if found.ok and not all_trees:
            logger.info("The issue trees are consistent.")
            return 0
        if not found.ok:
            reasons = ", ".join(f"{reason}: {count}" for reason, count in sorted(found.by_reason.items()))
            logger.info("Inconsistent trees: %d (%s).", len(found.root_ids), reasons)
            logger.info("Some of their stored tree ids: %s", list(found.root_ids[:_SAMPLE]))
        if not fix:
            logger.info("Run again with --fix to rebuild them from the parent links.")
            return 1
        done = await rebuild_trees(session, None if all_trees else found.seeds)
        after = await check_trees(session)
        await session.commit()
    logger.info("Renumbered %d issues in %d trees.", done.rows, done.trees)
    if done.unrooted:
        logger.info("Left alone, their parent chain loops: issue ids %s", list(done.unrooted[:_SAMPLE]))
    if not after.ok:
        logger.info("Still inconsistent: %d issues; set a valid parent on them and run again.", len(after.seeds))
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check the issue trees (sub-task hierarchy) and repair them from the parent links."
    )
    parser.add_argument("--fix", action="store_true", help="Rebuild the inconsistent trees.")
    parser.add_argument("--all", dest="all_trees", action="store_true", help="With --fix: rebuild every tree.")
    return parser


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    if args.all_trees and not args.fix:
        build_parser().error("--all needs --fix")
    try:
        sys.exit(asyncio.run(_main(fix=args.fix, all_trees=args.all_trees)))
    except Exception as exc:  # pragma: no cover - CLI surface
        # The error's type only: a database error's text can quote the statement and its ids.
        logger.error("The run failed: %s", type(exc).__name__)
        logger.debug("Details", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
