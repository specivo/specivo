"""Renumbering the nested set does not make the shifted issues look updated.

Adding a subtask, moving a subtree or moving an issue to the top level
rewrites ``lft``/``rgt`` (and, across trees, ``root_id``) of many other
issues. Those rows must keep their ``updated_at`` and ``lock_version``:
otherwise every sibling, cousin and ancestor shows up as recently updated in
lists, the dashboard activity and the "updated" sorts, and an open edit form
on any of them fails its optimistic-lock check. The issue whose parent
actually changes still gets a fresh ``updated_at`` and ``lock_version``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.services.issue_service import IssueService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_service = IssueService()
_OLD = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)


@pytest_asyncio.fixture
async def tracker(db_session: AsyncSession):
    status = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    priority = PriorityFactory.build(name="Normal", is_default=True, position=2)
    t = TrackerFactory.build(name="Task", default_status_id=status.id)
    db_session.add_all([priority, t])
    await db_session.commit()
    return t


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    proj = ProjectFactory.build(key="NSTS", name="Shift stamps", is_public=False)
    db_session.add(proj)
    await db_session.commit()
    return proj


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    user = AdminUserFactory.build(login="nsts_admin", status="active")
    db_session.add(user)
    await db_session.commit()
    return user


async def _issue(db: AsyncSession, project: Project, tracker, user: User, subject: str, parent: Issue | None = None):
    issue = await _service.create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=tracker.id,
            subject=subject,
            parent_id=parent.id if parent is not None else None,
        ),
        user,
    )
    await db.commit()
    await db.refresh(issue)
    return issue


@pytest_asyncio.fixture
async def forest(db_session, project, tracker, admin) -> dict[str, Issue]:
    """Two trees, every issue stamped long ago::

    A ─┬─ A1 ── A1a        B ── B1
       └─ A2 ── A2a
    """
    t: dict[str, Issue] = {}
    t["A"] = await _issue(db_session, project, tracker, admin, "Tree A")
    t["A1"] = await _issue(db_session, project, tracker, admin, "A1", parent=t["A"])
    t["A1a"] = await _issue(db_session, project, tracker, admin, "A1a", parent=t["A1"])
    t["A2"] = await _issue(db_session, project, tracker, admin, "A2", parent=t["A"])
    t["A2a"] = await _issue(db_session, project, tracker, admin, "A2a", parent=t["A2"])
    t["B"] = await _issue(db_session, project, tracker, admin, "Tree B")
    t["B1"] = await _issue(db_session, project, tracker, admin, "B1", parent=t["B"])
    await db_session.execute(update(Issue).where(Issue.project_id == project.id).values(updated_at=_OLD))
    await db_session.commit()
    for issue in t.values():
        await db_session.refresh(issue)
    return t


async def _stamps(db: AsyncSession, project_id: int) -> dict[int, tuple[datetime, int]]:
    rows = await db.execute(
        select(Issue.id, Issue.updated_at, Issue.lock_version).where(Issue.project_id == project_id)
    )
    return {issue_id: (updated_at, lock_version) for issue_id, updated_at, lock_version in rows.all()}


async def _assert_untouched(db: AsyncSession, project_id: int, before: dict, *, except_ids: set[int] = frozenset()):
    after = await _stamps(db, project_id)
    changed = sorted(i for i in before if i in after and i not in except_ids and after[i] != before[i])
    assert changed == [], f"stamps changed on shifted issues {changed}"


async def _assert_nested_set_valid(db: AsyncSession, project_id: int, *, gap_free: bool = True) -> None:
    """Every child sits inside its parent; with *gap_free*, each tree numbers 1..2n with no holes."""
    stmt = select(Issue).where(Issue.project_id == project_id).execution_options(populate_existing=True)
    issues = (await db.execute(stmt)).scalars().all()
    by_id = {i.id: i for i in issues}
    trees: dict[int, list[Issue]] = {}
    for issue in issues:
        trees.setdefault(issue.root_id, []).append(issue)
        if issue.parent_id is None:
            assert issue.root_id == issue.id, issue.subject
        else:
            parent = by_id[issue.parent_id]
            assert parent.root_id == issue.root_id, issue.subject
            assert parent.lft < issue.lft < issue.rgt < parent.rgt, issue.subject
    for members in trees.values():
        bounds = sorted([i.lft for i in members] + [i.rgt for i in members])
        if gap_free:
            assert bounds == list(range(1, 2 * len(members) + 1))
        else:
            assert len(bounds) == len(set(bounds))


async def _reparent(db: AsyncSession, issue: Issue, parent_id: int, user: User) -> None:
    await _service.update(db, issue, IssueUpdate(parent_id=parent_id, lock_version=issue.lock_version), user)
    await db.commit()


async def test_adding_a_subtask_keeps_other_stamps(db_session, project, tracker, admin, forest):
    before = await _stamps(db_session, project.id)

    await _issue(db_session, project, tracker, admin, "New under A1", parent=forest["A1"])

    # Ancestors (A, A1), sibling A2, cousin A2a, A1a and tree B were all shifted or untouched.
    await _assert_untouched(db_session, project.id, before)
    await _assert_nested_set_valid(db_session, project.id)


async def test_moving_a_subtree_in_the_same_tree_stamps_only_the_moved_issue(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)
    moved = forest["A1"]

    await _reparent(db_session, moved, forest["A2"].id, admin)

    after = await _stamps(db_session, project.id)
    assert after[moved.id][0] > _OLD
    assert after[moved.id][1] == before[moved.id][1] + 1
    await _assert_untouched(db_session, project.id, before, except_ids={moved.id})
    await _assert_nested_set_valid(db_session, project.id)


async def test_moving_a_subtree_to_another_tree_stamps_only_the_moved_issue(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)
    moved = forest["A1"]

    await _reparent(db_session, moved, forest["B1"].id, admin)

    after = await _stamps(db_session, project.id)
    assert after[moved.id][0] > _OLD
    # A1a changed root_id along with its parent; that is not an edit of A1a.
    await _assert_untouched(db_session, project.id, before, except_ids={moved.id})
    await _assert_nested_set_valid(db_session, project.id)


async def test_moving_a_subtree_to_the_top_level_stamps_only_the_moved_issue(db_session, project, admin, forest):
    """A1 has a right sibling (A2): it must stay in tree A, not leave with A1's subtree."""
    before = await _stamps(db_session, project.id)
    moved = forest["A1"]

    await _reparent(db_session, moved, 0, admin)

    after = await _stamps(db_session, project.id)
    assert after[moved.id][0] > _OLD
    await _assert_untouched(db_session, project.id, before, except_ids={moved.id})
    await _assert_nested_set_valid(db_session, project.id)


async def test_deleting_an_issue_keeps_other_stamps(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)
    gone = forest["A1a"]

    await _service.delete(db_session, gone, admin)
    await db_session.commit()

    await _assert_untouched(db_session, project.id, before, except_ids={gone.id})
    # Deletion leaves a hole in the numbering; the containment still holds.
    await _assert_nested_set_valid(db_session, project.id, gap_free=False)


async def test_moving_a_top_level_issue_to_the_top_level_writes_nothing(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)

    await _reparent(db_session, forest["B"], 0, admin)

    await _assert_untouched(db_session, project.id, before)
    await _assert_nested_set_valid(db_session, project.id)


async def test_moving_leftward_in_the_same_tree_stamps_only_the_moved_issue(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)
    moved = forest["A2a"]

    await _reparent(db_session, moved, forest["A1"].id, admin)

    after = await _stamps(db_session, project.id)
    assert after[moved.id][0] > _OLD
    await _assert_untouched(db_session, project.id, before, except_ids={moved.id})
    await _assert_nested_set_valid(db_session, project.id)


async def test_moving_a_root_with_children_under_another_tree_stamps_only_the_root(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)
    moved = forest["B"]

    await _reparent(db_session, moved, forest["A2"].id, admin)

    after = await _stamps(db_session, project.id)
    assert after[moved.id][0] > _OLD
    # B1 changed tree with B; that is not an edit of B1.
    await _assert_untouched(db_session, project.id, before, except_ids={moved.id})
    await _assert_nested_set_valid(db_session, project.id)
    b1 = (await db_session.execute(select(Issue.root_id).where(Issue.id == forest["B1"].id))).scalar_one()
    assert b1 == forest["A"].id


async def test_moving_under_the_current_parent_only_reorders(db_session, project, admin, forest):
    before = await _stamps(db_session, project.id)

    await _reparent(db_session, forest["A1"], forest["A"].id, admin)

    # The parent did not change: no issue counts as updated, A1 is now A's last child.
    await _assert_untouched(db_session, project.id, before)
    await _assert_nested_set_valid(db_session, project.id)
    order = await db_session.execute(select(Issue.id).where(Issue.parent_id == forest["A"].id).order_by(Issue.lft))
    assert order.scalars().all() == [forest["A2"].id, forest["A1"].id]
