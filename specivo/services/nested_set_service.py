"""Nested set tree management for issues.

Implements the nested set model (lft/rgt/root_id) for Issue hierarchy.
All tree-modifying operations acquire a PostgreSQL advisory transaction lock
on the root_id to prevent concurrent corruption.

Algorithm reference: classic nested set model (Celko, 2004).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import ScalarSelect

from specivo.core.constants import MAX_HIERARCHY_DEPTH
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.lock_namespaces import LockNamespace
from specivo.models.issue import Issue

logger = logging.getLogger(__name__)

MAX_DEPTH = MAX_HIERARCHY_DEPTH

#: Added to every bulk UPDATE that only renumbers the tree (``lft``/``rgt``/
#: ``root_id``). Without it the column's ``onupdate`` would stamp every shifted
#: row with ``now()``, so adding one subtask would make its siblings, cousins
#: and ancestors look recently updated. Renumbering is bookkeeping, not a change
#: to those issues. The issue whose parent really changes still gets a fresh
#: ``updated_at`` (and ``lock_version``) from the ORM flush that sets its
#: ``parent_id``. ``lock_version`` needs no entry: the ORM bumps it only in a
#: unit-of-work flush, never in a bulk UPDATE.
_KEEP_ROW_STAMPS: dict[str, Any] = {"updated_at": Issue.updated_at}

#: The columns that place an issue in its tree, re-read once the tree is locked.
_TREE_ATTRS = ["lft", "rgt", "root_id", "parent_id"]


def depth_exceeded_error(new_depth: int) -> ValidationError:
    """The error for a parent under which an issue would sit *new_depth* levels below its root.

    Depths count from 0 (a top-level issue); the message counts levels from 1,
    so the limit reads as "at most MAX_DEPTH levels". ``details`` keeps the
    0-based depth the API has always reported.
    """
    return ValidationError(
        message=_(
            "Hierarchy depth limit exceeded: with this parent the hierarchy, sub-tasks included, "
            "would be %(levels)s levels deep, and at most %(max)s are allowed."
        )
        % {"levels": new_depth + 1, "max": MAX_DEPTH},
        field="parent_id",
        details={"max_depth": MAX_DEPTH, "current_depth": new_depth},
    )


def _placed_root(issue: Issue) -> int:
    """The tree (root issue id) *issue* sits in; refused when it has none.

    A NULL ``root_id`` must never reach a tree statement: ``root_id = NULL``
    in a filter would read as "every issue without a tree".
    """
    if issue.root_id is None:
        raise ValidationError(
            message="An issue here has no place in an issue tree. "
            "An administrator can repair the trees with the issue-trees command.",
            field="parent_id",
        )
    return issue.root_id


class NestedSetService:
    """Nested set tree operations for Issue hierarchy."""

    # ------------------------------------------------------------------
    # Advisory lock helpers
    # ------------------------------------------------------------------

    async def _lock_tree(self, session: AsyncSession, root_id: int) -> None:
        """Take the advisory transaction lock of tree *root_id* (released at COMMIT or ROLLBACK).

        Two-key form in its own namespace, so it never waits on another
        feature's lock keyed by an issue id (the journal lock, say).
        """
        await session.execute(select(func.pg_advisory_xact_lock(int(LockNamespace.ISSUE_TREE), root_id)))
        logger.debug("Acquired advisory lock for tree root_id=%d", root_id)

    async def _reload_tree_attrs(self, session: AsyncSession, nodes: tuple[Issue, ...]) -> None:
        """Re-read where *nodes* sit: another transaction may have renumbered the tree before the lock."""
        for node in nodes:
            await session.refresh(node, attribute_names=_TREE_ATTRS)

    async def _lock_trees(self, session: AsyncSession, nodes: tuple[Issue, ...], extra: tuple[int, ...] = ()) -> None:
        """Lock the trees of *nodes* (and the trees *extra*), then re-read the nodes' places.

        Bounds loaded before the lock can be stale: a subtask created under
        another parent of the same tree shifts them. Roots are locked in
        ascending order, so two moves between the same two trees in opposite
        directions do not deadlock. A node that moved to another tree
        meanwhile has its new tree locked too, and is read again.
        """
        held: set[int] = set()
        while True:
            roots = {_placed_root(node) for node in nodes} | set(extra)
            pending = sorted(roots - held)
            if not pending:
                return
            for root_id in pending:
                await self._lock_tree(session, root_id)
                held.add(root_id)
            await self._reload_tree_attrs(session, nodes)

    # ------------------------------------------------------------------
    # Root insertion
    # ------------------------------------------------------------------

    async def insert_root(self, session: AsyncSession, issue: Issue) -> None:
        """Initialize a root issue with nested set values.

        A root issue is its own tree root: root_id = self.id, lft = 1, rgt = 2.
        The issue must already be flushed (have a real id) before calling this.
        """
        issue.root_id = issue.id
        issue.parent_id = None
        issue.lft = 1
        issue.rgt = 2
        await session.flush()
        logger.debug("Initialized root node id=%d as lft=1 rgt=2", issue.id)

    # ------------------------------------------------------------------
    # Child insertion
    # ------------------------------------------------------------------

    async def insert_child(self, session: AsyncSession, parent: Issue, child: Issue) -> None:
        """Insert child as the rightmost child of parent.

        Algorithm:
        1. Acquire advisory lock on parent's root_id
        2. child.lft = parent.rgt
        3. child.rgt = parent.rgt + 1
        4. Shift all nodes in the tree: lft >= parent.rgt → lft += 2
        5. Shift all nodes in the tree: rgt >= parent.rgt → rgt += 2
        6. Set child.parent_id = parent.id, child.root_id = parent.root_id

        The parent's rgt is updated in step 5 since parent.rgt >= parent.rgt.
        """
        if parent.root_id is None:
            raise ValidationError(
                message=f"Parent issue {parent.id} has no root_id set. Run insert_root on the parent first.",
                field="parent_id",
            )

        await self._lock_trees(session, (parent,))
        root_id = _placed_root(parent)
        insertion_point = parent.rgt  # child slots in here (read under the lock)

        # Shift existing nodes to make room
        await self._shift_bounds(session, root_id, past=insertion_point, delta=2, inclusive=True)

        # Position the child
        child.lft = insertion_point
        child.rgt = insertion_point + 1
        child.parent_id = parent.id
        child.root_id = root_id

        await session.flush()
        logger.debug(
            "Inserted child id=%d under parent id=%d (lft=%d rgt=%d root_id=%d)",
            child.id,
            parent.id,
            child.lft,
            child.rgt,
            root_id,
        )

    # ------------------------------------------------------------------
    # Move to new parent
    # ------------------------------------------------------------------

    async def move_to_parent(
        self,
        session: AsyncSession,
        issue: Issue,
        new_parent: Issue | None,
    ) -> None:
        """Move issue (and its subtree) to a new parent.

        If new_parent is None, the issue becomes a new root (its subtree is
        renumbered under the new root first, then the old tree's gap closes);
        an issue that already is a root is left alone.

        Algorithm (gap-based move — no sentinel values):
        1. Acquire advisory locks on old and new root trees, then re-read the bounds.
        2. Open gap at target position (shift boundaries in target tree).
        3. Refresh issue from DB (its boundaries may have shifted if same tree).
        4. Move subtree into the gap (single UPDATE: shift lft/rgt + set root_id).
        5. Close gap at old position.
        6. Update parent_id on the moved issue.

        No sentinel root_id is used — the subtree's root_id goes directly from
        old to new in the move UPDATE, avoiding FK constraint violations.

        Only the moved issue gets a new ``updated_at`` and ``lock_version``
        (its ``parent_id`` changes); the renumbered issues keep theirs.
        """
        if new_parent is not None:
            await self._lock_trees(session, (issue, new_parent))
            await self._check_move_target(session, issue, new_parent)
        else:
            await self._lock_trees(session, (issue,), extra=(issue.id,))
            if issue.parent_id is None and issue.root_id == issue.id:
                return  # already a top-level issue: nothing to renumber

        old_root_id = issue.root_id
        if new_parent is None:
            await self._move_to_root(session, issue)
        else:
            await self._move_under(session, issue, new_parent)

        logger.info(
            "Moved issue id=%d from root_id=%s to parent_id=%s root_id=%s",
            issue.id,
            old_root_id,
            new_parent.id if new_parent else None,
            issue.root_id,
        )

    async def _check_move_target(self, session: AsyncSession, issue: Issue, new_parent: Issue) -> None:
        """Refuse a parent that is *issue* itself or one of its descendants."""
        if new_parent.id == issue.id:
            raise ValidationError(
                message="An issue cannot be its own parent.",
                field="parent_id",
            )
        if await self.is_descendant_of(session, new_parent, issue):
            raise ValidationError(
                message="Cannot move an issue to one of its own descendants. "
                "This would create a cycle in the hierarchy.",
                field="parent_id",
            )

    async def _shift_bounds(
        self, session: AsyncSession, root_id: int, *, past: int, delta: int, inclusive: bool
    ) -> None:
        """Add *delta* to every ``lft`` and ``rgt`` of tree *root_id* past position *past*.

        Renumbering only: the shifted issues keep their ``updated_at``.
        """
        lft_beyond = Issue.lft >= past if inclusive else Issue.lft > past
        rgt_beyond = Issue.rgt >= past if inclusive else Issue.rgt > past
        # One statement: every row whose lft moves has its rgt move too (lft < rgt).
        await session.execute(
            update(Issue)
            .where(Issue.root_id == root_id, rgt_beyond)
            .values(
                lft=case((lft_beyond, Issue.lft + delta), else_=Issue.lft), rgt=Issue.rgt + delta, **_KEEP_ROW_STAMPS
            )
        )

    async def _move_to_root(self, session: AsyncSession, issue: Issue) -> None:
        """Make *issue* (with its subtree) a tree of its own; the caller holds the locks."""
        old_root_id, old_lft, old_rgt = _placed_root(issue), issue.lft, issue.rgt
        # Renumber the subtree from 1 under its new root_id first: closing the
        # gap first would slide the right siblings into [old_lft, old_rgt], and
        # this UPDATE would carry them off into the new tree too.
        lft_shift = 1 - old_lft
        await session.execute(
            update(Issue)
            .where(Issue.root_id == old_root_id, Issue.lft >= old_lft, Issue.rgt <= old_rgt)
            .values(lft=Issue.lft + lft_shift, rgt=Issue.rgt + lft_shift, root_id=issue.id, **_KEEP_ROW_STAMPS)
        )
        # Then close the gap it left (the subtree no longer has old_root_id).
        await self._shift_bounds(session, old_root_id, past=old_rgt, delta=old_lft - old_rgt - 1, inclusive=False)

        issue.parent_id = None
        await session.flush()
        await session.refresh(issue)

    async def _move_under(self, session: AsyncSession, issue: Issue, new_parent: Issue) -> None:
        """Move *issue* (with its subtree) to the rightmost child of *new_parent*; the caller holds the locks."""
        old_root_id = _placed_root(issue)
        new_root_id = _placed_root(new_parent)
        subtree_width = issue.rgt - issue.lft + 1

        # Open a gap at the insertion point (new_parent.rgt)
        insertion_point = new_parent.rgt
        await self._shift_bounds(session, new_root_id, past=insertion_point, delta=subtree_width, inclusive=True)

        # The issue's lft/rgt may have shifted if it is in the same tree
        await session.refresh(issue)
        cur_lft = issue.lft
        cur_rgt = issue.rgt

        # Move the subtree into the gap
        lft_jump = insertion_point - cur_lft
        await session.execute(
            update(Issue)
            .where(Issue.root_id == old_root_id, Issue.lft >= cur_lft, Issue.rgt <= cur_rgt)
            .values(lft=Issue.lft + lft_jump, rgt=Issue.rgt + lft_jump, root_id=new_root_id, **_KEEP_ROW_STAMPS)
        )

        # Close the gap at the old position (same tree: old_root_id == new_root_id)
        await self._shift_bounds(session, old_root_id, past=cur_rgt, delta=-subtree_width, inclusive=False)

        issue.parent_id = new_parent.id
        await session.flush()
        await session.refresh(issue)

    # ------------------------------------------------------------------
    # Subtree queries
    # ------------------------------------------------------------------

    async def get_descendants(self, session: AsyncSession, issue: Issue) -> list[Issue]:
        """Get all descendants of issue (all nodes in its subtree, excluding itself).

        Uses: WHERE root_id = ? AND lft > ? AND rgt < ?
        Result is ordered by lft (depth-first traversal order).
        """
        if issue.root_id is None:
            return []
        result = await session.execute(
            select(Issue)
            .where(
                Issue.root_id == issue.root_id,
                Issue.lft > issue.lft,
                Issue.rgt < issue.rgt,
            )
            .order_by(Issue.lft)
        )
        return list(result.scalars().all())

    async def get_ancestors(self, session: AsyncSession, issue: Issue) -> list[Issue]:
        """Get all ancestors of issue (from root to direct parent).

        Uses: WHERE root_id = ? AND lft < ? AND rgt > ?
        Result is ordered by lft (root-first order).
        """
        if issue.root_id is None:
            return []
        result = await session.execute(
            select(Issue)
            .where(
                Issue.root_id == issue.root_id,
                Issue.lft < issue.lft,
                Issue.rgt > issue.rgt,
            )
            .order_by(Issue.lft)
        )
        return list(result.scalars().all())

    async def get_direct_children(self, session: AsyncSession, issue: Issue) -> list[Issue]:
        """Get direct children only (parent_id == issue.id)."""
        result = await session.execute(select(Issue).where(Issue.parent_id == issue.id).order_by(Issue.lft))
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Relationship checks
    # ------------------------------------------------------------------

    async def is_ancestor_of(self, session: AsyncSession, issue: Issue, potential_descendant: Issue) -> bool:  # noqa: ARG002
        """Check if issue is an ancestor of potential_descendant.

        True when issue.lft < potential_descendant.lft < potential_descendant.rgt < issue.rgt
        and they share the same root_id.
        """
        if issue.root_id is None or potential_descendant.root_id is None:
            return False
        if issue.root_id != potential_descendant.root_id:
            return False
        return issue.lft < potential_descendant.lft and potential_descendant.rgt < issue.rgt

    @staticmethod
    def _subtree_height_expr(issue_id: int) -> ScalarSelect[Any]:
        """SQL for how many levels lie below issue *issue_id* (0 for a leaf).

        One recursive CTE down ``parent_id``. The recursion stops at
        MAX_DEPTH levels, which is already over any limit, so a corrupted
        cycle cannot make it run forever.
        """
        child = aliased(Issue)
        levels = (
            select(Issue.id.label("id"), literal(1).label("level"))
            .where(Issue.parent_id == issue_id)
            .cte("subtree_levels", recursive=True)
        )
        levels = levels.union_all(
            select(child.id, levels.c.level + 1).where(child.parent_id == levels.c.id, levels.c.level < MAX_DEPTH)
        )
        return select(func.coalesce(func.max(levels.c.level), 0)).scalar_subquery()

    async def subtree_height(self, session: AsyncSession, issue: Issue) -> int:
        """Return how many levels lie below *issue* (0 for a leaf), in one query."""
        return int(await session.scalar(select(self._subtree_height_expr(issue.id))) or 0)

    async def is_descendant_of(self, session: AsyncSession, issue: Issue, potential_ancestor: Issue) -> bool:
        """Check if issue is a descendant of potential_ancestor."""
        return await self.is_ancestor_of(session, potential_ancestor, issue)

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    async def validate_parent(self, session: AsyncSession, issue: Issue, parent: Issue) -> None:
        """Validate that a parent assignment is valid.

        Raises ValidationError if:
        - parent is the issue itself (self-reference)
        - parent is a descendant of issue (would create a cycle)
        - the resulting depth of the issue or of its deepest descendant
          (the subtree moves with it) would exceed MAX_DEPTH

        The depth check is one statement: the parent's ancestors from the
        nested set and the height of the issue's subtree from a recursive CTE.
        """
        if parent.id == issue.id:
            raise ValidationError(
                message="An issue cannot be its own parent.",
                field="parent_id",
            )

        # Check cycle: parent must not be a descendant of issue
        if issue.root_id is not None and await self.is_ancestor_of(session, issue, parent):
            raise ValidationError(
                message="Cannot set parent to a descendant of this issue. This would create a cycle in the hierarchy.",
                field="parent_id",
            )

        await self.check_depth(session, parent, issue)

    async def check_depth(self, session: AsyncSession, parent: Issue, issue: Issue | None = None) -> None:
        """Raise ``ValidationError`` when *issue* (or a new issue, if None) may not go under *parent* for depth.

        The deepest issue that moves is *issue*'s deepest descendant: its depth
        is the parent's depth + 1 + the height of *issue*'s subtree.
        """
        parent_depth = (
            select(func.count())
            .select_from(Issue)
            .where(Issue.root_id == parent.root_id, Issue.lft < parent.lft, Issue.rgt > parent.rgt)
            .scalar_subquery()
        )
        height = self._subtree_height_expr(issue.id) if issue is not None and issue.id is not None else literal(0)
        row = (await session.execute(select(parent_depth, height))).one()
        new_depth = int(row[0]) + 1 + int(row[1])
        if new_depth >= MAX_DEPTH:
            raise depth_exceeded_error(new_depth)

    # ------------------------------------------------------------------
    # Parent attribute derivation
    # ------------------------------------------------------------------

    async def recalculate_parent_attributes(self, session: AsyncSession, parent: Issue) -> None:
        """Recalculate parent's derived attributes from its direct children.

        Updates:
        - done_ratio: weighted average by estimated_hours; equal weight if no estimates
        - start_date: MIN of children's start_dates (ignores None)
        - due_date: MAX of children's due_dates (ignores None)

        Only updates the parent; does NOT recurse up the tree.
        Callers are responsible for recursing if needed.

        Workflow field rules do not judge these values: they are derived
        from the children, whose own writes the rules judged, so a read-only
        or required date or progress on the parent's status never refuses or
        stops the roll-up (refusing it would leave the parent out of step
        with its children).
        """
        children = await self.get_direct_children(session, parent)
        if not children:
            # No children — nothing to derive
            return

        # --- done_ratio: weighted average by estimated_hours ---
        total_hours = sum((c.estimated_hours or Decimal(0)) for c in children)
        if total_hours > 0:
            weighted_sum = sum(c.done_ratio * (c.estimated_hours or Decimal(0)) for c in children)
            parent.done_ratio = int(round(weighted_sum / total_hours))
        else:
            # Equal weight when no estimates
            parent.done_ratio = int(round(sum(c.done_ratio for c in children) / len(children)))

        # --- start_date: MIN of children (exclude None) ---
        start_dates = [c.start_date for c in children if c.start_date is not None]
        if start_dates:
            parent.start_date = min(start_dates)

        # --- due_date: MAX of children (exclude None) ---
        due_dates = [c.due_date for c in children if c.due_date is not None]
        if due_dates:
            parent.due_date = max(due_dates)

        await session.flush()
        logger.debug(
            "Recalculated parent id=%d: done_ratio=%d start_date=%s due_date=%s",
            parent.id,
            parent.done_ratio,
            parent.start_date,
            parent.due_date,
        )

    async def recalculate_ancestors(self, session: AsyncSession, issue: Issue) -> None:
        """Recalculate attributes for all ancestors of issue, bottom-up."""
        ancestors = await self.get_ancestors(session, issue)
        # Reverse to process bottom-up (closest parent first)
        for ancestor in reversed(ancestors):
            await self.recalculate_parent_attributes(session, ancestor)
