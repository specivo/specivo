"""Rebuilt text links inherit the date of the stored source."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from specivo.core.time_window import parse_window
from specivo.models.entity_link import EntityLink
from specivo.models.wiki import WikiContent
from specivo.services.wiki_service import WikiService
from tests.integration.link_graph_helpers import build_world, comment, issue, links, page, rebuild

pytestmark = pytest.mark.integration
_EARLY = datetime(2025, 6, 1, tzinfo=UTC)
_LATER = datetime(2025, 6, 2, tzinfo=UTC)


async def test_rebuilt_issue_and_comment_links_keep_their_source_dates(db_session):
    world = await build_world(db_session, "SDIG")
    target = await issue(db_session, world, world.home, "Planning")
    source = await issue(db_session, world, world.home, "Overview", f"See {target.display_key}.")
    note = await comment(db_session, world, source, f"Also see {target.display_key}.")
    source.created_at = target.created_at = _EARLY
    note.created_at = _LATER
    await db_session.commit()
    await rebuild(db_session, source, note)
    query = select(EntityLink.created_at).where(EntityLink.target_issue_id == target.id).order_by(EntityLink.created_at)
    assert list(await db_session.scalars(query)) == [_EARLY, _LATER]
    graph = await links.get_links(
        db_session, world.reader, ("issue", source.id), window=parse_window(as_of="2025-06-02T00:00:00Z")
    )
    assert {edge.at for edge in graph.edges} == {_EARLY, _LATER}


async def test_restored_wiki_links_keep_the_first_version_date(db_session):
    world = await build_world(db_session, "SDWK")
    source = await page(db_session, world, world.home, "Overview", "See [[Planning]].")
    target = await page(db_session, world, world.home, "Planning")
    await db_session.execute(
        update(WikiContent).where(WikiContent.page_id.in_([source.id, target.id])).values(created_at=_EARLY)
    )
    await db_session.commit()
    await rebuild(db_session, source)

    wiki = WikiService()
    await wiki.delete_page(db_session, source.id, world.admin)
    await rebuild(db_session, source)
    query = select(EntityLink.created_at).where(EntityLink.source_wiki_page_id == source.id)
    assert await db_session.scalar(query) is None
    await wiki.restore_page(db_session, source.id, project_id=world.home.id, actor=world.admin)
    await rebuild(db_session, source)

    assert await db_session.scalar(query) == _EARLY
    graph = await links.get_links(
        db_session, world.reader, ("wiki_page", source.id), window=parse_window(as_of="2025-06-02")
    )
    assert {edge.at for edge in graph.edges} == {_EARLY}

    project_graph = await links.get_project_graph(
        db_session, world.reader, world.home.id, kinds={"wiki_link"}, window=parse_window(as_of="2025-06-02")
    )
    assert {edge.at for edge in project_graph.edges} == {_EARLY}
