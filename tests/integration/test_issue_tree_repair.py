"""Checking and rebuilding issue trees from ``parent_id`` (``specivo.services.issue_tree_repair``).

The corrupted trees are made the way the old move to the top level made
them: close the gap in the old tree first, then renumber and re-root
everything in the moved issue's old range (which by then holds its later
siblings too). A loop in ``parent_id`` is written directly.

``serial``: the rebuild locks the whole ``issues`` table, which would make
other xdist workers wait on it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from specivo.services.issue_tree_repair import check_trees, rebuild_trees, repair_trees
from specivo.services.nested_set_service import NestedSetService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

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
    proj = ProjectFactory.build(key="ITRP", name="Tree repair", is_public=False)
    db_session.add(proj)
    await db_session.commit()
    return proj


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    user = AdminUserFactory.build(login="itrp_admin", status="active")
    db_session.add(user)
    await db_session.commit()
    return user


async def _issue(db: AsyncSession, project: Project, tracker, user: User, subject: str, parent: int | None = None):
    issue = await _service.create(
        db,
        project,
        IssueCreate(project_key=project.key, tracker_id=tracker.id, subject=subject, parent_id=parent),
        user,
    )
    await db.commit()
    return issue.id


@pytest_asyncio.fixture
async def ids(db_session, project, tracker, admin) -> dict[str, int]:
    """Three trees, stamped long ago::

    A ─┬─ A1 ── A1a        B ── B1 ── B2        C ─┬─ C1
       ├─ A2 ── A2a                                └─ C2
       └─ A3
    """
    t: dict[str, int] = {}
    for name, parent in (
        ("A", None),
        ("A1", "A"),
        ("A1a", "A1"),
        ("A2", "A"),
        ("A2a", "A2"),
        ("A3", "A"),
        ("B", None),
        ("B1", "B"),
        ("B2", "B1"),
        ("C", None),
        ("C1", "C"),
        ("C2", "C"),
    ):
        t[name] = await _issue(db_session, project, tracker, admin, name, t[parent] if parent else None)
    await db_session.execute(update(Issue).where(Issue.project_id == project.id).values(updated_at=_OLD))
    await db_session.commit()
    return t


async def _old_move_to_top(db: AsyncSession, issue_id: int) -> None:
    """What the old ``move_to_parent(issue, None)`` did: close the gap first, then re-root the old range."""
    await db.execute(
        text("""
        WITH m AS (SELECT root_id, lft, rgt, rgt - lft + 1 AS w FROM issues WHERE id = :id)
        UPDATE issues i SET lft = i.lft - m.w FROM m WHERE i.root_id = m.root_id AND i.lft > m.rgt
        """),
        {"id": issue_id},
    )
    await db.execute(
        text("""
        WITH m AS (SELECT root_id, lft, rgt, rgt - lft + 1 AS w FROM issues WHERE id = :id)
        UPDATE issues i SET rgt = i.rgt - m.w FROM m WHERE i.root_id = m.root_id AND i.rgt > m.rgt
        """),
        {"id": issue_id},
    )
    await db.execute(
        text("""
        WITH m AS (SELECT root_id, lft, rgt FROM issues WHERE id = :id)
        UPDATE issues i SET lft = i.lft + 1 - m.lft, rgt = i.rgt + 1 - m.lft, root_id = :id
          FROM m WHERE i.root_id = m.root_id AND i.lft >= m.lft AND i.rgt <= m.rgt
        """),
        {"id": issue_id},
    )
    await db.execute(text("UPDATE issues SET parent_id = NULL WHERE id = :id"), {"id": issue_id})
    await db.commit()


async def _loop(db: AsyncSession, ids: dict[str, int]) -> None:
    """B1 and B2 become each other's parent."""
    await db.execute(text("UPDATE issues SET parent_id = :b2 WHERE id = :b1"), {"b1": ids["B1"], "b2": ids["B2"]})
    await db.commit()


async def _rows(db: AsyncSession, project_id: int) -> dict[int, tuple]:
    stmt = select(Issue.id, Issue.parent_id, Issue.root_id, Issue.lft, Issue.rgt, Issue.updated_at, Issue.lock_version)
    rows = await db.execute(stmt.where(Issue.project_id == project_id).execution_options(populate_existing=True))
    return {row[0]: tuple(row[1:]) for row in rows.all()}


def _assert_valid(rows: dict[int, tuple], members: set[int]) -> None:
    """The issues in *members* form gap-free nested sets that agree with ``parent_id``."""
    trees: dict[int, list[int]] = {}
    for issue_id in members:
        parent_id, root_id, lft, rgt, *_ = rows[issue_id]
        trees.setdefault(root_id, []).append(issue_id)
        if parent_id is None:
            assert root_id == issue_id
        else:
            p_root, p_lft, p_rgt = rows[parent_id][1:4]
            assert p_root == root_id and p_lft < lft < rgt < p_rgt, issue_id
    for members_ids in trees.values():
        bounds = sorted([rows[i][2] for i in members_ids] + [rows[i][3] for i in members_ids])
        assert bounds == list(range(1, 2 * len(members_ids) + 1))


def _stamps(rows: dict[int, tuple]) -> dict[int, tuple]:
    return {issue_id: row[4:] for issue_id, row in rows.items()}


async def test_healthy_trees_pass_and_are_not_written(db_session, project, ids):
    before = await _rows(db_session, project.id)

    assert (await check_trees(db_session)).ok
    done = await rebuild_trees(db_session, None)

    assert done.rows == 0
    assert await _rows(db_session, project.id) == before


async def test_the_old_move_corruption_is_reported_and_repaired(db_session, project, ids):
    await _old_move_to_top(db_session, ids["A1"])
    corrupted = await _rows(db_session, project.id)
    # The old move's shape: A2 (with A2a) slid into A1's old range and left tree A with it.
    assert corrupted[ids["A2"]][1] == corrupted[ids["A2a"]][1] == ids["A1"]
    assert corrupted[ids["A3"]][1] == ids["A"]

    found = await check_trees(db_session)
    assert found.by_reason["root_mismatch"] == 1  # A2 against its parent A
    assert ids["A1"] in found.root_ids  # A2 sits in A1's tree; the rebuild walks up to A
    assert ids["C"] not in found.root_ids

    found, done = await repair_trees(db_session)
    await db_session.commit()

    assert done is not None and done.unrooted == ()
    rows = await _rows(db_session, project.id)
    _assert_valid(rows, set(rows))
    assert rows[ids["A2"]][1] == rows[ids["A3"]][1] == ids["A"]
    assert rows[ids["A2"]][2] < rows[ids["A3"]][2]  # sibling order kept
    assert rows[ids["A1a"]][1] == ids["A1"]
    assert _stamps(rows) == _stamps(corrupted)
    for name in ("C", "C1", "C2", "B", "B1", "B2"):
        assert rows[ids[name]] == corrupted[ids[name]], name
    assert (await check_trees(db_session)).ok


async def test_a_parent_loop_is_reported_and_left_alone(db_session, project, ids):
    await _old_move_to_top(db_session, ids["A1"])
    await _loop(db_session, ids)
    corrupted = await _rows(db_session, project.id)

    found = await check_trees(db_session)
    assert found.by_reason["outside_parent"] >= 1

    done = await rebuild_trees(db_session, found.seeds)
    await db_session.commit()

    assert set(done.unrooted) == {ids["B1"], ids["B2"]}
    rows = await _rows(db_session, project.id)
    for name in ("B1", "B2"):
        assert rows[ids[name]] == corrupted[ids[name]], name
    # B lost its only child to the loop: a lone root now. The rest is whole.
    assert rows[ids["B"]][2:4] == (1, 2)
    _assert_valid(rows, set(rows) - {ids["B1"], ids["B2"]})
    assert _stamps(rows) == _stamps(corrupted)

    again = await check_trees(db_session)
    assert set(again.root_ids) == {ids["B"]}  # only the loop's tree stays reported
    assert (await rebuild_trees(db_session, again.seeds)).rows == 0


async def test_rebuilding_one_tree_leaves_the_others(db_session, project, ids):
    await _old_move_to_top(db_session, ids["A1"])
    await db_session.execute(text("UPDATE issues SET lft = 40, rgt = 41 WHERE id = :id"), {"id": ids["C2"]})
    await db_session.commit()
    before = await _rows(db_session, project.id)

    done = await rebuild_trees(db_session, [ids["C"]])
    await db_session.commit()

    rows = await _rows(db_session, project.id)
    assert done.trees == 1
    assert rows[ids["C2"]][2:4] == (4, 5)
    for name in ("A", "A1", "A2", "A3"):
        assert rows[ids[name]] == before[ids[name]], name


async def test_the_second_run_writes_nothing(db_session, project, ids):
    await _old_move_to_top(db_session, ids["A1"])
    await repair_trees(db_session)
    await db_session.commit()

    found, done = await repair_trees(db_session)

    assert found.ok and done is None
    assert (await rebuild_trees(db_session, None)).rows == 0


async def test_the_cli_wants_fix_with_all():
    from specivo.cli.issue_trees import build_parser, main

    assert build_parser().parse_args(["--fix", "--all"]).all_trees
    with pytest.raises(SystemExit) as exc:
        main(["--all"])
    assert exc.value.code == 2


async def test_a_carried_sibling_goes_back_after_the_left_sibling(db_session, project, ids):
    """Moving A2 to the top took A3 along; A3's lft (1, in A2's numbering) is below A1's, yet it stays after A1."""
    await _old_move_to_top(db_session, ids["A2"])
    corrupted = await _rows(db_session, project.id)
    assert corrupted[ids["A3"]][1] == ids["A2"] and corrupted[ids["A3"]][2] < corrupted[ids["A1"]][2]

    await repair_trees(db_session)
    await db_session.commit()

    rows = await _rows(db_session, project.id)
    _assert_valid(rows, set(rows))
    assert rows[ids["A3"]][:2] == (ids["A"], ids["A"])
    assert rows[ids["A1"]][2] < rows[ids["A3"]][2]
    assert _stamps(rows) == _stamps(corrupted)


async def test_a_root_without_a_tree_is_repaired(db_session, project, tracker, admin, ids):
    lone = await _issue(db_session, project, tracker, admin, "Lone")
    await db_session.execute(text("UPDATE issues SET root_id = NULL, lft = 7, rgt = 9 WHERE id = :id"), {"id": lone})
    await db_session.commit()

    found = await check_trees(db_session)
    assert found.by_reason["bad_root"] == 1 and lone in found.seeds

    await repair_trees(db_session)
    await db_session.commit()

    rows = await _rows(db_session, project.id)
    assert rows[lone][:4] == (None, lone, 1, 2)
    assert (await check_trees(db_session)).ok


async def test_tree_queries_read_the_repaired_tree(db_session, project, ids):
    await _old_move_to_top(db_session, ids["A1"])
    await repair_trees(db_session)
    await db_session.commit()

    nested = NestedSetService()
    a = await db_session.get(Issue, ids["A"], populate_existing=True)
    a2a = await db_session.get(Issue, ids["A2a"], populate_existing=True)
    a1 = await db_session.get(Issue, ids["A1"], populate_existing=True)

    assert [i.id for i in await nested.get_descendants(db_session, a)] == [ids["A2"], ids["A2a"], ids["A3"]]
    assert [i.id for i in await nested.get_ancestors(db_session, a2a)] == [ids["A"], ids["A2"]]
    assert [i.id for i in await nested.get_descendants(db_session, a1)] == [ids["A1a"]]
