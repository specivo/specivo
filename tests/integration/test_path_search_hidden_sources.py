"""Path search: what the reader cannot see never spends a row cap, and a target counts where it is now.

``find_path`` reads each hop's edges with a row cap of the remaining node
budget plus one; a read that reaches the cap makes a miss
``budget_exhausted`` instead of "no path". Each test asks the same question
before and after adding a cap's worth of content the reader may not see, all
of it linking into the path's start, and expects the very same answer:

- text links written in issues of a project the reader cannot see;
- text links written in private comments;
- text links written in pages of a wiki whose module is off (for an admin too);
- relations and parent/child edges to issues the reader may not see, under
  every time window.

A link written with a moved issue's old key is followed by the readers of the
issue's current project, as ``get_links`` shows it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import EnabledModule, Project
from specivo.models.relation import IssueRelation
from specivo.models.tag import Tag, TagLink
from specivo.models.user import User
from specivo.services.entity_link_query import NO_PATH, find_path
from specivo.services.link_graph_admin_service import project_stats
from specivo.services.permission_service import clear_role_cache
from tests.factories.project import ProjectFactory
from tests.integration.link_graph_helpers import World, build_world, comment, grant, issue, links, page, rebuild

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# A budget of 5 with both ends discovered leaves 3 nodes: each read is capped at 4 rows.
BUDGET = 5
HIDDEN_ROWS = 4


@pytest.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr("specivo.services.entity_link_query.ENTITY_LINKS_PATH_NODE_BUDGET", BUDGET)
    return await build_world(db_session, "PSH")


async def _ends(db: AsyncSession, world: World) -> tuple[Issue, int]:
    """A visible issue with no visible links, and a visible page no path reaches."""
    start = await issue(db, world, world.home, "Lonely start")
    island = await page(db, world, world.home, "Island")
    return start, island.id


async def _ask(db: AsyncSession, user: User, start: Issue, island_id: int, window: TimeWindow | None = None) -> dict:
    clear_role_cache(db)
    return (await find_path(db, user, ("issue", start.id), ("wiki_page", island_id), window=window)).as_dict()


async def test_links_written_in_a_hidden_project_take_no_place_under_the_cap(db_session, world):
    db = db_session
    start, island = await _ends(db, world)
    before = await _ask(db, world.reader, start, island)
    assert before["reason"] == NO_PATH
    sources = [
        await issue(db, world, world.hidden, f"Hidden mention {n}", f"See {start.display_key}")
        for n in range(HIDDEN_ROWS)
    ]
    await rebuild(db, *sources)
    assert await _ask(db, world.reader, start, island) == before
    # The admin, who sees them, follows them and runs out of budget.
    assert (await _ask(db, world.admin, start, island))["reason"] != NO_PATH


async def test_links_in_private_comments_take_no_place_under_the_cap(db_session, world):
    db = db_session
    start, island = await _ends(db, world)
    before = await _ask(db, world.reader, start, island)
    holder = await issue(db, world, world.home, "Commented")
    notes = [
        await comment(db, world, holder, f"Note {n} on {start.display_key}", private=True) for n in range(HIDDEN_ROWS)
    ]
    await rebuild(db, *notes)
    assert await _ask(db, world.reader, start, island) == before
    # The admin, who may read private notes, follows them and runs out of budget.
    assert (await _ask(db, world.admin, start, island))["reason"] != NO_PATH


async def _module_off_wiki(db: AsyncSession, world: World, start: Issue) -> Project:
    """A project the reader may read, whose pages mention *start*, and whose wiki module is then turned off."""
    off = ProjectFactory.build(key="PSHW", name="PSH Wiki off", is_public=False)
    db.add(off)
    await db.flush()
    db.add_all([EnabledModule(project_id=off.id, name="wiki"), EnabledModule(project_id=off.id, name="issue_tracking")])
    await db.commit()
    await grant(db, world.reader, off, ["view_issues", "view_wiki"])
    pages = [await page(db, world, off, f"Off page {n}", f"About {start.display_key}") for n in range(HIDDEN_ROWS)]
    await rebuild(db, *pages)
    stored = await db.scalar(select(func.count()).select_from(EntityLink).where(EntityLink.target_issue_id == start.id))
    assert stored == HIDDEN_ROWS
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == off.id, EnabledModule.name == "wiki"))
    await db.commit()
    return off


async def test_links_in_a_module_off_wiki_take_no_place_under_the_cap_for_anyone(db_session, world):
    db = db_session
    start, island = await _ends(db, world)
    before = {who.login: await _ask(db, who, start, island) for who in (world.reader, world.admin)}
    await _module_off_wiki(db, world, start)
    for who in (world.reader, world.admin):
        assert await _ask(db, who, start, island) == before[who.login], who.login


async def test_admin_stats_leave_out_links_into_a_module_off_wiki(db_session, world):
    db = db_session
    off = ProjectFactory.build(key="PSHS", name="PSH Stats off", is_public=False)
    db.add(off)
    await db.flush()
    db.add(EnabledModule(project_id=off.id, name="wiki"))
    await db.commit()
    await page(db, world, off, "Target")
    probe = await page(db, world, world.home, "Probe", f"[[{off.key}:Target]] [[{off.key}:Missing]]")
    await rebuild(db, probe)
    clear_role_cache(db)
    on = await project_stats(db, world.admin, world.home.id)
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == off.id, EnabledModule.name == "wiki"))
    await db.commit()
    clear_role_cache(db)
    gone = await project_stats(db, world.admin, world.home.id)
    assert on["total"] - gone["total"] == 2
    assert all(row["target_ref"] != "missing" for row in gone["top_unresolved"])


@pytest.mark.parametrize(
    "window",
    [
        None,
        TimeWindow(since=datetime(2000, 1, 1, tzinfo=UTC)),
        TimeWindow(until=datetime(2100, 1, 1, tzinfo=UTC)),
        TimeWindow(since=datetime(2000, 1, 1, tzinfo=UTC), until=datetime(2100, 1, 1, tzinfo=UTC)),
        TimeWindow(as_of=datetime.now(UTC) + timedelta(days=1)),
    ],
    ids=["none", "since", "until", "since-until", "as_of"],
)
async def test_hidden_relations_and_children_take_no_place_under_the_cap(db_session, world, window):
    db = db_session
    start, island = await _ends(db, world)
    before = await _ask(db, world.reader, start, island, window)
    assert before["reason"] == NO_PATH
    for n in range(HIDDEN_ROWS):
        other = await issue(db, world, world.hidden, f"Hidden related {n}")
        db.add(
            IssueRelation(
                issue_from_id=start.id if n % 2 else other.id,
                issue_to_id=other.id if n % 2 else start.id,
                relation_type="relates",
            )
        )
        child = await issue(db, world, world.home, f"Private child {n}", private=True)
        child.parent_id = start.id
    await db.commit()
    assert await _ask(db, world.reader, start, island, window) == before
    assert (await _ask(db, world.admin, start, island, window))["reason"] != NO_PATH


async def test_tags_left_from_a_hidden_project_take_no_place_under_the_cap(db_session, world):
    """An issue moved out of a hidden project keeps that project's tags: a tag path never counts them."""
    db = db_session
    start, island = await _ends(db, world)
    before = await _ask_tagged(db, world.reader, start, island)
    assert before["reason"] == NO_PATH
    for n in range(HIDDEN_ROWS):
        tag = Tag(project_id=world.hidden.id, name=f"left-behind-{n}")
        db.add(tag)
        await db.flush()
        db.add(TagLink(tag_id=tag.id, issue_id=start.id))
    await db.commit()
    assert await _ask_tagged(db, world.reader, start, island) == before
    assert await _ask_tagged(db, world.admin, start, island) != before


async def _ask_tagged(db: AsyncSession, user: User, start: Issue, island_id: int) -> dict:
    clear_role_cache(db)
    path = await find_path(db, user, ("issue", start.id), ("wiki_page", island_id), types=["tagged"])
    return path.as_dict()


async def test_a_link_written_with_a_moved_issues_old_key_is_followed_by_readers_of_its_new_project(db_session, world):
    db = db_session
    moved = await issue(db, world, world.home, "Moved here")
    # As the move left it: the old key, of a project the reader cannot see, still names the issue.
    db.add(IssueRefAlias(old_project_key=world.hidden.key, old_sequence_number=7, issue_id=moved.id))
    await db.commit()
    probe = await page(db, world, world.home, "Probe", f"Was {world.hidden.key}-7")
    await rebuild(db, probe)
    stored = (await db.execute(EntityLink.__table__.select().where(EntityLink.source_wiki_page_id == probe.id))).one()
    assert stored.target_issue_id == moved.id
    assert stored.target_project_id == world.hidden.id

    clear_role_cache(db)
    shown = await links.get_links(db, world.reader, ("wiki_page", probe.id), direction="out")
    assert [e.target for e in shown.edges] == [moved.display_key]
    path = await find_path(db, world.reader, ("wiki_page", probe.id), ("issue", moved.id))
    assert path.reason is None, path.as_dict()
    assert [n.ref for n in path.nodes or []] == [f"wiki:{world.home.key}/probe", moved.display_key]
