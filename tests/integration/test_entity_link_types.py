"""The item-type registry against the database: roots, other projects, unknown types, the reader."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError
from specivo.models.attachment import Attachment
from specivo.services.entity_link_reader import GraphReader
from specivo.services.entity_link_service import resolve_root
from specivo.services.entity_link_types import ATTACHMENT, ISSUE, WIKI_PAGE, UnknownItemTypeError
from tests.integration.link_graph_helpers import World, build_world, issue, page, wiki_ref

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ELT")


async def test_roots_resolve_through_their_handlers(db_session, world):
    own = await issue(db_session, world, world.home, "Own")
    doc = await page(db_session, world, world.home, "Runbook")
    assert await resolve_root(db_session, world.reader, own.display_key) == (ISSUE, own.id)
    assert await resolve_root(db_session, world.reader, f"issue:{own.display_key.lower()}") == (ISSUE, own.id)
    assert await resolve_root(db_session, world.reader, wiki_ref(world.home, "runbook")) == (WIKI_PAGE, doc.id)


async def test_refs_of_another_project_the_reader_cannot_see_are_refused(db_session, world):
    secret = await issue(db_session, world, world.hidden, "Secret")
    await page(db_session, world, world.hidden, "Hidden Page")
    with pytest.raises(NotFoundError):
        await resolve_root(db_session, world.reader, secret.display_key)
    with pytest.raises(AppError):
        await resolve_root(db_session, world.reader, wiki_ref(world.hidden, "hidden-page"))
    # The admin reaches both.
    assert await resolve_root(db_session, world.admin, secret.display_key) == (ISSUE, secret.id)


async def test_unknown_and_non_root_types_are_not_found(db_session, world):
    own = await issue(db_session, world, world.home, "With a file")
    chart = Attachment(
        container_type="Issue",
        container_id=own.id,
        filename="chart.png",
        disk_filename="elt-chart-1",
        filesize=1,
        author_id=world.admin.id,
    )
    db_session.add(chart)
    await db_session.commit()
    for ref in ("glossary:ELTH-1", f"attachment:{chart.id}", "attachment:nope", "commit:abcdef12", "pr:1"):
        with pytest.raises(NotFoundError):
            await resolve_root(db_session, world.admin, ref)


async def test_reader_loads_by_type_and_refuses_unknown_types(db_session, world):
    own = await issue(db_session, world, world.home, "Own")
    private = await issue(db_session, world, world.home, "Private", private=True)
    secret = await issue(db_session, world, world.hidden, "Secret")
    chart = Attachment(
        container_type="Issue",
        container_id=secret.id,
        filename="chart.png",
        disk_filename="elt-chart-2",
        filesize=1,
        author_id=world.admin.id,
    )
    db_session.add(chart)
    await db_session.commit()

    reader = GraphReader(db_session, world.reader)
    nodes = [(ISSUE, own.id), (ISSUE, private.id), (ISSUE, secret.id), (ATTACHMENT, chart.id), ("tag", 1)]
    await reader.load(nodes)
    assert [reader.visible(node) for node in nodes[:4]] == [True, False, False, False]
    # Not loaded yet: not visible.
    assert not reader.visible((WIKI_PAGE, 10**6))
    with pytest.raises(UnknownItemTypeError):
        reader.visible(("glossary", 1))
    # Loading ignores what is not an item (hubs are the hub reader's).
    await reader.load([("glossary", 1)])


async def test_anonymous_reader_never_sees_attachments(db_session, world):
    from specivo.services.anonymous_user_service import get_anonymous_user

    world.home.is_public = True
    own = await issue(db_session, world, world.home, "Public issue")
    chart = Attachment(
        container_type="Issue",
        container_id=own.id,
        filename="chart.png",
        disk_filename="elt-chart-3",
        filesize=1,
        author_id=world.admin.id,
    )
    db_session.add(chart)
    await db_session.commit()
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None

    reader = GraphReader(db_session, anonymous)
    await reader.load([(ATTACHMENT, chart.id)])
    assert not reader.visible((ATTACHMENT, chart.id))
    # The same file is visible to the admin through its issue.
    admin = GraphReader(db_session, world.admin)
    await admin.load([(ATTACHMENT, chart.id)])
    assert admin.visible((ATTACHMENT, chart.id))
