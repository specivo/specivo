"""Repair issue trees damaged by the old move to the top level.

Create Date: 2026-12-17
Revision ID: 0152
Revises: 0151

Moving a sub-task to the top level closed the gap in its old tree before
renumbering the moved subtree, so siblings after the moved issue (and their
sub-tasks) could slide into its range and be carried into the new tree:
their ``root_id`` and ``lft``/``rgt`` no longer matched their ``parent_id``.
Lists, ancestors and descendants then showed them in the wrong tree.

The upgrade checks every tree in one statement (joins on the primary key and
one pass over ``issues``: well under a second for 200,000 issues when
nothing is wrong) and renumbers from ``parent_id`` only the trees it
reports. Siblings keep their order where it can be recovered: their current
``lft``, with a carried sibling put back where the move left a hole among
its parent's other children. Rows are written with plain SQL, so ``updated_at`` and ``lock_version`` stay as
they are. Issues whose ``parent_id`` chain loops are left alone and logged.
Running it again changes nothing.

The statements are a frozen copy of ``specivo.services.issue_tree_repair``
(a test keeps them equal);
``python -m specivo.cli.issue_trees`` checks (and with ``--fix`` repairs)
later.

Downgrade does nothing: the old numbering was wrong.
"""

from __future__ import annotations

import logging
from collections import Counter

from sqlalchemy import Integer, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY

from alembic import op

revision = "0152"
down_revision = "0151"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_CHECK = """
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

_UNROOTED = """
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
) CYCLE id SET looped USING trail
SELECT start FROM up GROUP BY start HAVING NOT bool_or(parent_id IS NULL AND NOT looped) ORDER BY start
"""

_REBUILD = """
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
) CYCLE id SET looped USING trail,
tops AS (SELECT DISTINCT id FROM up WHERE parent_id IS NULL AND NOT looped),
scope AS (SELECT id FROM members UNION SELECT id FROM issues WHERE root_id IN (SELECT id FROM tops)),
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

_SEEDS = bindparam("seeds", type_=ARRAY(Integer))


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(text("LOCK TABLE issues IN SHARE ROW EXCLUSIVE MODE"))
    rows = bind.execute(text(_CHECK)).all()
    if not rows:
        logger.info("issues: every tree is consistent, nothing to repair")
        return
    reasons = Counter(reason for reason, _id, _root in rows)
    logger.info("issues: inconsistent tree rows found: %s", dict(sorted(reasons.items())))
    params = {"seeds": sorted({issue_id for _r, issue_id, _root in rows})}
    unrooted = bind.execute(text(_UNROOTED).bindparams(_SEEDS), params).scalars().all()
    if unrooted:
        logger.warning("issues: parent chain loops, left alone: issue ids %s", list(unrooted))
    roots = bind.execute(text(_REBUILD).bindparams(_SEEDS), params).scalars().all()
    logger.info("issues: renumbered %d issues in %d trees", len(roots), len(set(roots)))


def downgrade() -> None:
    """Nothing to undo: the numbering before the repair was wrong."""
