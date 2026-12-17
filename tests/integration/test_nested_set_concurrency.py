"""Two transactions adding subtasks to one tree: the second reads the bounds again under the tree lock.

Session two loads parent P2 first; session one then adds a subtask under P1
(left of P2) and commits, which shifts P2's bounds. Session two adds its
subtask under P2 with the P2 it loaded. Reading the bounds after taking the
lock puts the subtask inside P2. Without that re-read (the old code, played by
turning it off) the subtask lands inside P1 while its parent is P2.

``serial``: both sessions commit for real, on their own connections, and the
rows are deleted at the end.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.issue_tree_repair import check_trees
from specivo.services.nested_set_service import NestedSetService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_KEY = "NSCC"
_NAME = "Nested set concurrency"
_LOGIN = "nscc_admin"


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        async with factory() as s:
            project_ids = select(Project.id).where(Project.key == _KEY).scalar_subquery()
            await s.execute(delete(Issue).where(Issue.project_id == project_ids))
            await s.execute(delete(Project).where(Project.key == _KEY))
            for model in (Tracker, IssueStatus, IssuePriority):
                await s.execute(delete(model).where(model.name == _NAME))
            await s.execute(delete(User).where(User.login == _LOGIN))
            await s.commit()
        await engine.dispose()


async def _tree(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    """R with children P1 and P2, committed."""
    nested = NestedSetService()
    async with factory() as s:
        user = AdminUserFactory.build(login=_LOGIN, status="active")
        status = StatusFactory.build(name=_NAME, position=1, category="backlog")
        s.add_all([user, status])
        await s.flush()
        tracker = TrackerFactory.build(name=_NAME, default_status_id=status.id)
        priority = PriorityFactory.build(name=_NAME, position=1)
        project = ProjectFactory.build(key=_KEY, identifier="nscc", name=_NAME)
        s.add_all([tracker, priority, project])
        await s.flush()
        made: dict[str, Issue] = {}
        for seq, (name, parent) in enumerate((("R", None), ("P1", "R"), ("P2", "R")), start=1):
            issue = Issue(
                project_id=project.id,
                project_key=project.key,
                sequence_number=seq,
                tracker_id=tracker.id,
                status_id=status.id,
                priority_id=priority.id,
                author_id=user.id,
                subject=name,
            )
            s.add(issue)
            await s.flush()
            if parent is None:
                await nested.insert_root(s, issue)
            else:
                await nested.insert_child(s, made[parent], issue)
            made[name] = issue
        await s.commit()
        return {name: issue.id for name, issue in made.items()}


async def _child_of(s: AsyncSession, parent: Issue, subject: str, seq: int) -> Issue:
    child = Issue(
        project_id=parent.project_id,
        project_key=parent.project_key,
        sequence_number=seq,
        tracker_id=parent.tracker_id,
        status_id=parent.status_id,
        priority_id=parent.priority_id,
        author_id=parent.author_id,
        subject=subject,
    )
    s.add(child)
    await s.flush()
    await NestedSetService().insert_child(s, parent, child)
    return child


async def _subtasks_under_both_parents(factory: async_sessionmaker[AsyncSession], ids: dict[str, int]) -> int:
    async with factory() as two:
        p2 = await two.get(Issue, ids["P2"])  # loaded before session one shifts it
        async with factory() as one:
            p1 = await one.get(Issue, ids["P1"])
            await _child_of(one, p1, "Under P1", 4)
            await one.commit()
        child = await _child_of(two, p2, "Under P2", 5)
        await two.commit()
        return child.id


async def _broken_here(factory: async_sessionmaker[AsyncSession]) -> set[int]:
    """The issues of this test's project that the tree check reports."""
    async with factory() as s:
        found = await check_trees(s)
        mine = await s.execute(select(Issue.id).where(Issue.project_key == _KEY))
        return set(found.seeds) & set(mine.scalars().all())


async def test_the_bounds_are_read_again_under_the_lock(sessions):
    ids = await _tree(sessions)

    child_id = await _subtasks_under_both_parents(sessions, ids)

    assert await _broken_here(sessions) == set()
    async with sessions() as s:
        child = await s.get(Issue, child_id)
        p2 = await s.get(Issue, ids["P2"])
        assert p2.lft < child.lft < child.rgt < p2.rgt


async def test_without_the_re_read_the_tree_breaks(sessions, monkeypatch):
    """The old code path: the stale P2 bounds put the subtask inside P1."""

    async def _no_reload(self, session, nodes):
        return None

    monkeypatch.setattr(NestedSetService, "_reload_tree_attrs", _no_reload)
    ids = await _tree(sessions)

    await _subtasks_under_both_parents(sessions, ids)

    assert await _broken_here(sessions)
