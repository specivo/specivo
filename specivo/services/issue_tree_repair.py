"""Check and rebuild the nested set (``lft``/``rgt``/``root_id``) of issue trees from ``parent_id``.

``parent_id`` is the truth; the nested set is derived from it. An older move
to the top level renumbered the wrong rows: siblings after the moved issue
could leave their tree along with it (wrong ``root_id``, bounds outside their
parent). This module finds trees in such a state and renumbers them.

- :func:`check_trees` lists what is wrong, by reason, in one statement: each
  part is a join on the primary key or one pass over ``issues``.
- :func:`rebuild_trees` renumbers whole trees in one statement: a recursive
  walk down ``parent_id`` from each real root. Siblings keep their current
  ``lft`` order. A carried sibling (its stored ``root_id`` differs from its
  parent's) is numbered in another tree, so its ``lft`` says nothing about
  its place; it goes where the old move left a hole among its parent's other
  children: before the first child that follows a gap in the numbering, or
  last when there is none. The order is kept where it can be recovered; a
  gap left by a deleted issue can put it in another place. Only rows whose
  numbers change are written, with plain SQL: ``updated_at`` and
  ``lock_version`` stay as they are. Issues whose ``parent_id`` chain loops
  (or hangs below a loop) have no root to number them from: they are left
  alone and reported.

Migration ``0152`` holds a frozen copy of the statements for given issues
(``CHECK_SQL``, ``UNROOTED_SEEDS_SQL``, ``REBUILD_SEEDS_SQL``); a test keeps
the two the same.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import Integer, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: One row per problem: (reason, issue id, the issue's stored root_id).
CHECK_SQL = """
SELECT 'root_mismatch', c.id, c.root_id FROM issues c JOIN issues p ON p.id = c.parent_id
 WHERE c.root_id IS DISTINCT FROM p.root_id
UNION ALL
SELECT 'outside_parent', c.id, c.root_id FROM issues c JOIN issues p ON p.id = c.parent_id
 WHERE c.root_id IS NOT DISTINCT FROM p.root_id AND NOT (p.lft < c.lft AND c.rgt < p.rgt)
UNION ALL
SELECT 'bad_root', id, root_id FROM issues WHERE parent_id IS NULL AND root_id IS DISTINCT FROM id
UNION ALL
SELECT 'bad_bounds', id, root_id FROM issues WHERE lft >= rgt
UNION ALL
SELECT 'duplicate_bound', min(id), root_id FROM (
    SELECT id, root_id, lft AS bound FROM issues UNION ALL SELECT id, root_id, rgt FROM issues
) b WHERE root_id IS NOT NULL GROUP BY root_id, bound HAVING count(*) > 1
UNION ALL
SELECT 'sibling_overlap', id, root_id FROM (
    SELECT id, root_id, lft, lag(rgt) OVER (PARTITION BY parent_id ORDER BY lft, id) AS prev_rgt
      FROM issues WHERE parent_id IS NOT NULL
) s WHERE prev_rgt > lft
"""

#: Given issues (``:seeds``) and every issue sharing a stored root_id with one
#: of them, walked up to their real roots. The walk stops where a chain loops.
_WALK_UP = """
WITH RECURSIVE
seed AS (SELECT id, root_id FROM issues WHERE id = ANY(:seeds)),
members AS (
    SELECT id, parent_id FROM issues
     WHERE id IN (SELECT id FROM seed) OR root_id IN (SELECT root_id FROM seed WHERE root_id IS NOT NULL)
),
up (start, id, parent_id) AS (
    SELECT id, id, parent_id FROM members
    UNION ALL
    SELECT up.start, i.id, i.parent_id FROM up JOIN issues i ON i.id = up.parent_id
) CYCLE id SET looped USING trail"""

#: The real roots reached, and the issues whose places may be read: the walked
#: issues and everything stored in the roots' trees.
_SEED_TREES = (
    _WALK_UP  # noqa: S608 - constant SQL, no input
    + """,
tops AS (SELECT DISTINCT id FROM up WHERE parent_id IS NULL AND NOT looped),
scope AS (SELECT id FROM members UNION SELECT id FROM issues WHERE root_id IN (SELECT id FROM tops))"""
)

_ALL_TREES = """
WITH RECURSIVE
tops AS (SELECT id FROM issues WHERE parent_id IS NULL),
scope AS (SELECT id FROM issues)"""

#: Renumber every tree under ``tops``. Per parent, ``hole`` is the lft of the
#: first child (of those numbered in the parent's tree) that follows a gap;
#: carried children sort just before it. Preorder position ``pos`` (1-based,
#: per tree) and depth ``d`` give ``lft = 2*pos - d - 1``; ``rgt = lft +
#: 2*descendants + 1``.
_RENUMBER = """,
holes AS (
    SELECT parent_id, min(lft) AS hole FROM (
        SELECT c.parent_id, c.lft,
               c.lft - coalesce(lag(c.rgt) OVER (PARTITION BY c.parent_id ORDER BY c.lft, c.id), p.lft) AS step
          FROM issues c JOIN scope s ON s.id = c.id JOIN issues p ON p.id = c.parent_id
         WHERE c.root_id IS NOT DISTINCT FROM p.root_id
    ) g WHERE step > 1 GROUP BY parent_id
),
keyed AS (
    SELECT c.id, CASE WHEN c.root_id IS DISTINCT FROM p.root_id
                      THEN coalesce(2 * h.hole::bigint, 4294967296) ELSE 2 * c.lft::bigint + 1 END AS key
      FROM issues c JOIN scope s ON s.id = c.id JOIN issues p ON p.id = c.parent_id
      LEFT JOIN holes h ON h.parent_id = c.parent_id
),
down (id, root, depth, sortkey, anc) AS (
    SELECT id, id, 0, ARRAY[]::bigint[], ARRAY[]::int[] FROM tops
    UNION ALL
    SELECT c.id, d.root, d.depth + 1,
           d.sortkey || ARRAY[coalesce(k.key, 2 * c.lft::bigint + 1), c.lft::bigint, c.id::bigint], d.anc || d.id
      FROM down d JOIN issues c ON c.parent_id = d.id LEFT JOIN keyed k ON k.id = c.id
) CYCLE id SET looped USING trail,
numbered AS (
    SELECT id, root, depth, anc, row_number() OVER (PARTITION BY root ORDER BY sortkey) AS pos
      FROM down WHERE NOT looped
),
below AS (SELECT a AS id, count(*) AS n FROM numbered, unnest(anc) AS a GROUP BY a),
target AS (
    SELECT n.id, n.root, (2 * n.pos - n.depth - 1)::int AS lft,
           (2 * n.pos - n.depth + 2 * coalesce(b.n, 0))::int AS rgt
      FROM numbered n LEFT JOIN below b ON b.id = n.id
)
UPDATE issues i SET lft = t.lft, rgt = t.rgt, root_id = t.root
  FROM target t
 WHERE i.id = t.id AND (i.lft, i.rgt, i.root_id) IS DISTINCT FROM (t.lft, t.rgt, t.root)
RETURNING t.root
"""

#: Of the given issues' trees: the issues reached from no root (their chain loops).
UNROOTED_SEEDS_SQL = (
    _WALK_UP
    + """
SELECT start FROM up GROUP BY start HAVING NOT bool_or(parent_id IS NULL AND NOT looped) ORDER BY start
"""
)

#: Of every issue: those reached from no root.
UNROOTED_ALL_SQL = """
WITH RECURSIVE down (id) AS (
    SELECT id FROM issues WHERE parent_id IS NULL
    UNION ALL
    SELECT c.id FROM down d JOIN issues c ON c.parent_id = d.id
) CYCLE id SET looped USING trail
SELECT id FROM issues WHERE NOT EXISTS (SELECT 1 FROM down WHERE down.id = issues.id) ORDER BY id
"""

REBUILD_SEEDS_SQL = _SEED_TREES + _RENUMBER
REBUILD_ALL_SQL = _ALL_TREES + _RENUMBER

_SEEDS = bindparam("seeds", type_=ARRAY(Integer))


@dataclass(frozen=True)
class TreeCheck:
    """What :func:`check_trees` found: per reason, the issues to rebuild from and their stored tree ids."""

    by_reason: Counter[str] = field(default_factory=Counter)
    seeds: tuple[int, ...] = ()
    root_ids: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.seeds


@dataclass(frozen=True)
class TreeRebuild:
    """What :func:`rebuild_trees` did: rows renumbered, trees they belong to, issues left alone."""

    rows: int
    trees: int
    unrooted: tuple[int, ...]


async def lock_issues(session: AsyncSession) -> None:
    """Hold off issue writes until the transaction ends (reads go on): ``SHARE ROW EXCLUSIVE`` on ``issues``."""
    await session.execute(text("LOCK TABLE issues IN SHARE ROW EXCLUSIVE MODE"))


async def check_trees(session: AsyncSession) -> TreeCheck:
    """List the inconsistent issue trees (read only)."""
    rows = (await session.execute(text(CHECK_SQL))).all()
    by_reason: Counter[str] = Counter(reason for reason, _id, _root in rows)
    seeds = tuple(sorted({issue_id for _r, issue_id, _root in rows}))
    root_ids = tuple(sorted({root for _r, _id, root in rows if root is not None}))
    return TreeCheck(by_reason=by_reason, seeds=seeds, root_ids=root_ids)


async def rebuild_trees(session: AsyncSession, issue_ids: Sequence[int] | None = None) -> TreeRebuild:
    """Renumber the trees holding *issue_ids* (every tree when None) from ``parent_id``.

    "The tree holding" an issue is every issue with its stored ``root_id``,
    each walked up to its real root, and everything below those roots. Takes
    the :func:`lock_issues` lock. The caller commits.
    """
    await lock_issues(session)
    if issue_ids is None:
        unrooted_stmt, rebuild_stmt, params = text(UNROOTED_ALL_SQL), text(REBUILD_ALL_SQL), {}
    else:
        unrooted_stmt = text(UNROOTED_SEEDS_SQL).bindparams(_SEEDS)
        rebuild_stmt = text(REBUILD_SEEDS_SQL).bindparams(_SEEDS)
        params = {"seeds": list(issue_ids)}
    unrooted = tuple((await session.execute(unrooted_stmt, params)).scalars().all())
    if unrooted:
        logger.warning("Issues whose parent chain loops, left alone: %s", list(unrooted))
    roots = (await session.execute(rebuild_stmt, params)).scalars().all()
    result = TreeRebuild(rows=len(roots), trees=len(set(roots)), unrooted=unrooted)
    logger.info("Renumbered %d issues in %d trees", result.rows, result.trees)
    return result


async def repair_trees(session: AsyncSession) -> tuple[TreeCheck, TreeRebuild | None]:
    """Check under the :func:`lock_issues` lock, and rebuild only the trees the check reports. The caller commits."""
    await lock_issues(session)
    found = await check_trees(session)
    if found.ok:
        return found, None
    return found, await rebuild_trees(session, found.seeds)
