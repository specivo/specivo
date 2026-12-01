"""Rebuilding a source's text links is a diff: a link still in the text keeps its row.

- an edit that keeps ``X-1`` and adds ``X-3`` leaves the ``X-1`` row (id and
  ``created_at``) alone, deletes only the row of the reference that went and
  inserts one row for the new one, each with origin ``text``;
- rebuilding twice in a row changes nothing;
- an unresolved link keeps its row when its target appears;
- typed links of the source are untouched;
- two rebuilds of one source in parallel sessions (committed data) end with
  one row per link and no error.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.entity_link_service import EntityLinkService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, issue, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

LONG_AGO = datetime(2025, 1, 2, 3, 4, tzinfo=UTC)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "LRD")


async def _rows(db: AsyncSession, source: Issue) -> dict[str, tuple[int, datetime, str, int | None]]:
    stmt = select(EntityLink).where(EntityLink.source_issue_id == source.id)
    links = (await db.execute(stmt.execution_options(populate_existing=True))).scalars()
    return {link.target_ref: (link.id, link.created_at, link.origin, link.target_wiki_page_id) for link in links}


async def _edit(db: AsyncSession, source: Issue, description: str) -> None:
    source.description = description
    await db.commit()


async def test_kept_links_keep_their_row_and_only_changes_are_written(db_session, world):
    one, two, three = [await issue(db_session, world, world.home, name) for name in ("One", "Two", "Three")]
    source = await issue(db_session, world, world.home, "Source", f"See {one.display_key} and {two.display_key}.")
    await rebuild(db_session, source)
    first = await _rows(db_session, source)
    assert set(first) == {one.display_key, two.display_key}
    assert {origin for _id, _at, origin, _page in first.values()} == {"text"}
    # The test runs in one transaction, where now() never moves: age the row so "kept" is visible.
    await db_session.execute(
        update(EntityLink).where(EntityLink.id == first[one.display_key][0]).values(created_at=LONG_AGO)
    )
    await db_session.commit()

    await _edit(db_session, source, f"See {one.display_key} and now {three.display_key}.")
    await rebuild(db_session, source)
    second = await _rows(db_session, source)
    assert set(second) == {one.display_key, three.display_key}
    assert second[one.display_key][:2] == (first[one.display_key][0], LONG_AGO)
    assert second[three.display_key][0] not in {row[0] for row in first.values()}
    assert second[three.display_key][2] == "text"

    await rebuild(db_session, source)
    assert await _rows(db_session, source) == second


async def test_an_unresolved_link_keeps_its_row_when_the_target_appears(db_session, world):
    source = await issue(db_session, world, world.home, "Source", "Read [[Tide Tables]] first.")
    await rebuild(db_session, source)
    [(link_id, _at, _origin, target)] = (await _rows(db_session, source)).values()
    assert target is None

    tides = await page(db_session, world, world.home, "Tide Tables")
    await rebuild(db_session, source)
    assert list((await _rows(db_session, source)).values()) == [(link_id, _at, "text", tides.id)]


async def test_a_kept_link_follows_its_source_to_another_project(db_session, world):
    target = await issue(db_session, world, world.home, "Target")
    source = await issue(db_session, world, world.home, "Source", f"See {target.display_key}.")
    await rebuild(db_session, source)
    [(link_id, _at, _origin, _page)] = (await _rows(db_session, source)).values()

    source.project_id = world.hidden.id  # what a move does to the column the rebuild reads
    await db_session.commit()
    await rebuild(db_session, source)
    link = await db_session.get(EntityLink, link_id)
    assert link is not None
    assert link.source_project_id == world.hidden.id


async def test_typed_links_survive_a_rebuild(db_session, world):
    handbook = await page(db_session, world, world.home, "Handbook")
    source = await issue(db_session, world, world.home, "Source", "Nothing linked yet.")
    typed = EntityLink(
        source_type="issue",
        source_issue_id=source.id,
        source_project_id=world.home.id,
        kind=KIND_TYPED_LINK,
        target_type="wiki_page",
        target_wiki_page_id=handbook.id,
        target_project_id=world.home.id,
        target_ref=handbook.slug,
        link_type="documents",
        origin="person",
        created_by_id=world.admin.id,
    )
    db_session.add(typed)
    await db_session.commit()
    await _edit(db_session, source, "Now it names [[Handbook]].")
    await rebuild(db_session, source)
    rows = (
        await db_session.execute(
            select(EntityLink.kind, EntityLink.origin).where(EntityLink.source_issue_id == source.id)
        )
    ).all()
    assert sorted(rows) == [(KIND_TYPED_LINK, "person"), ("wiki_link", "text")]


@pytest.mark.serial
async def test_two_parallel_rebuilds_of_one_source_end_with_one_row_per_link(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as setup:
        status = StatusFactory.build(name="Lrd Race Open")
        setup.add(status)
        await setup.flush()
        tracker = TrackerFactory.build(name="Lrd Race Task", default_status_id=status.id)
        priority = PriorityFactory.build(name="Lrd Race Normal")
        project = ProjectFactory.build(key="LRDRACE", identifier="lrdrace")
        author = UserFactory.build(login="lrd_race_author", status="active")
        setup.add_all([tracker, priority, project, author])
        await setup.flush()
        common = {
            "project_id": project.id,
            "project_key": project.key,
            "tracker_id": tracker.id,
            "status_id": status.id,
            "priority_id": priority.id,
            "author_id": author.id,
        }
        target = IssueFactory.build(**common, sequence_number=1, subject="Target")
        setup.add(target)
        await setup.flush()
        source = IssueFactory.build(
            **common, sequence_number=2, subject="Source", description=f"Depends on {project.key}-1 and [[Charts]]."
        )
        setup.add(source)
        await setup.commit()
    try:

        async def _rebuild() -> None:
            async with factory() as s:
                await EntityLinkService().rebuild_source(s, "issue", source.id)
                await asyncio.sleep(0.05)
                await s.commit()

        await asyncio.gather(_rebuild(), _rebuild(), _rebuild())

        async with factory() as check:
            rows = list(
                (
                    await check.execute(select(EntityLink.target_ref).where(EntityLink.source_issue_id == source.id))
                ).scalars()
            )
            assert len(rows) == 2
            assert "LRDRACE-1" in rows
    finally:
        async with factory() as cleanup:
            await cleanup.execute(delete(Issue).where(Issue.project_id == project.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id == author.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()
