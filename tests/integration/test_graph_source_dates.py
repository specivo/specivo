"""Text links a full rebuild or an import writes take the date of their source; live edits are dated now."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from specivo.core.time_window import parse_window
from specivo.core.utils import utcnow
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.tag import Tag, TagLink
from specivo.models.wiki import WikiContent, WikiPage
from tests.integration.link_graph_helpers import build_world, comment, issue, links, page, rebuild

pytestmark = pytest.mark.integration
_EARLY = datetime(2025, 6, 1, tzinfo=UTC)
_LATER = datetime(2025, 6, 2, tzinfo=UTC)


async def _full_rebuild(db, *sources: Issue | WikiPage | Journal) -> None:
    """Rebuild *sources* as a full rebuild, an import or a restore does: new rows dated by their source."""
    kinds = {Issue: "issue", WikiPage: "wiki_page", Journal: "journal"}
    keys = [(kinds[type(source)], source.id) for source in sources]
    assert await links.rebuild_sources(db, keys, source_dated=True) == []
    await db.commit()


async def _imported_pages(db, *pages: WikiPage) -> None:
    """Make *pages* look imported: the row is new, the first recorded version is old."""
    await db.execute(
        update(WikiContent).where(WikiContent.page_id.in_([p.id for p in pages])).values(created_at=_EARLY)
    )
    await db.commit()


async def test_rebuilt_issue_and_comment_links_keep_their_source_dates(db_session):
    world = await build_world(db_session, "SDIG")
    target = await issue(db_session, world, world.home, "Planning")
    source = await issue(db_session, world, world.home, "Overview", f"See {target.display_key}.")
    note = await comment(db_session, world, source, f"Also see {target.display_key}.")
    source.created_at = target.created_at = _EARLY
    note.created_at = _LATER
    await db_session.commit()
    await _full_rebuild(db_session, source, note)
    query = select(EntityLink.created_at).where(EntityLink.target_issue_id == target.id).order_by(EntityLink.created_at)
    assert list(await db_session.scalars(query)) == [_EARLY, _LATER]
    graph = await links.get_links(
        db_session, world.reader, ("issue", source.id), window=parse_window(as_of="2025-06-02T00:00:00Z")
    )
    assert {edge.at for edge in graph.edges} == {_EARLY, _LATER}


async def test_a_link_added_by_a_live_edit_is_dated_by_the_edit(db_session):
    world = await build_world(db_session, "SDLV")
    first = await issue(db_session, world, world.home, "Planning")
    second = await issue(db_session, world, world.home, "Budget")
    source = await issue(db_session, world, world.home, "Overview", f"See {first.display_key}.")
    source.created_at = first.created_at = second.created_at = _EARLY
    await db_session.commit()
    await _full_rebuild(db_session, source)

    before = utcnow() - timedelta(minutes=1)
    source.description = f"See {first.display_key} and {second.display_key}."
    await db_session.commit()
    await rebuild(db_session, source)  # the queued task after the edit

    dates = dict(
        (
            await db_session.execute(
                select(EntityLink.target_issue_id, EntityLink.created_at).where(EntityLink.source_issue_id == source.id)
            )
        ).all()
    )
    assert dates[first.id] == _EARLY  # kept from the earlier rebuild
    assert dates[second.id] >= before  # added now, not backdated to the issue's creation
    then = await links.get_links(
        db_session, world.reader, ("issue", source.id), window=parse_window(as_of="2025-06-02")
    )
    assert {edge.target for edge in then.edges} == {first.display_key}


async def test_rebuilt_wiki_links_take_the_first_version_date(db_session):
    world = await build_world(db_session, "SDWK")
    source = await page(db_session, world, world.home, "Overview", "See [[Planning]].")
    target = await page(db_session, world, world.home, "Planning")
    await _imported_pages(db_session, source, target)
    await _full_rebuild(db_session, source)

    query = select(EntityLink.created_at).where(EntityLink.source_wiki_page_id == source.id)
    assert await db_session.scalar(query) == _EARLY
    graph = await links.get_links(
        db_session, world.reader, ("wiki_page", source.id), window=parse_window(as_of="2025-06-02")
    )
    assert {edge.at for edge in graph.edges} == {_EARLY}

    project_graph = await links.get_project_graph(
        db_session, world.reader, world.home.id, kinds={"wiki_link"}, window=parse_window(as_of="2025-06-02")
    )
    assert {edge.at for edge in project_graph.edges} == {_EARLY}


async def test_tag_members_and_page_hierarchy_use_the_first_version_date(db_session):
    world = await build_world(db_session, "SDTH")
    top = await page(db_session, world, world.home, "Handbook")
    chapter = await page(db_session, world, world.home, "Handbook chapter")
    chapter.parent_id = top.id
    tag = Tag(project_id=world.home.id, name="sdth-tag")
    db_session.add(tag)
    await db_session.flush()
    db_session.add(TagLink(tag_id=tag.id, wiki_page_id=chapter.id, created_at=_EARLY))
    await db_session.commit()
    await _imported_pages(db_session, top, chapter)
    window = parse_window(as_of="2025-06-02")

    tagged = await links.get_links(db_session, world.reader, ("tag", tag.id), kinds=["tagged"], window=window)
    assert "Handbook chapter" in {node.title for node in tagged.nodes}

    hierarchy = await links.get_project_graph(
        db_session, world.reader, world.home.id, kinds={"parent", "child"}, window=window
    )
    assert {node.title for node in hierarchy.nodes} >= {"Handbook", "Handbook chapter"}
