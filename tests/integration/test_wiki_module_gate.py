"""What switching a project's wiki module off hides, at every place that checks it.

One test per place that reads "wiki module enabled and ``view_wiki``" (or the
module alone), each asserting what a user sees with the module off: pages
leave the link graph (nodes, edges, broken links, wiki refs as roots), the
tag and concept hubs stop counting the wiki, tag reads and writes are refused,
the MCP wiki tools are refused, concept extraction stops reading the pages,
the link graph stats stop counting links into that wiki, and the REST page
route answers as it does for a project without a wiki.

Admins are pinned too: the module gate applies to them wherever it did
before, and the places that let a global admin through before still do.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.models.project import EnabledModule, Project
from specivo.models.tag import Tag
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.auth_service import _make_access_token
from specivo.services.concept_extraction import extract_project
from specivo.services.entity_link_nodes import HubReader
from specivo.services.entity_link_service import resolve_root
from specivo.services.link_graph_admin_service import project_stats
from specivo.services.permission_service import Permission
from specivo.services.tag_service import TagService
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.integration.concept_helpers import FakeModel, _no_queued_extraction, enable
from tests.integration.link_graph_helpers import World, build_world, grant, issue, links, page, rebuild, wiki_ref

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

assert _no_queued_extraction  # the autouse fixture, imported to be active here


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "WMG")


async def _wiki_off(db: AsyncSession, project: Project) -> None:
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki"))
    await db.commit()


async def _user(db: AsyncSession, login: str) -> User:
    user = UserFactory.build(login=login, status="active")
    db.add(user)
    await db.commit()
    return user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


# ---------------------------------------------------------------------------
# Link graph: pages as nodes (entity_link_types.WikiPageType.load_visible)
# ---------------------------------------------------------------------------


async def test_pages_leave_the_graph_when_the_wiki_is_off(db_session, world):
    await page(db_session, world, world.home, "Guide")
    root = await issue(db_session, world, world.home, "Needs guide", "[[Guide]]")
    await rebuild(db_session, root)
    for user in (world.reader, world.admin):
        graph = await links.get_links(db_session, user, ("issue", root.id))
        assert [e.target for e in graph.edges] == [wiki_ref(world.home, "guide")]

    await _wiki_off(db_session, world.home)

    for user in (world.reader, world.admin):
        graph = await links.get_links(db_session, user, ("issue", root.id))
        assert graph.edges == []
        assert all(n.type != "wiki_page" for n in graph.nodes)


# ---------------------------------------------------------------------------
# Link graph: a wiki ref as root (entity_link_types.WikiPageType.resolve)
# ---------------------------------------------------------------------------


async def test_a_wiki_root_is_not_found_when_the_wiki_is_off(db_session, world):
    guide = await page(db_session, world, world.home, "Guide")
    ref = wiki_ref(world.home, "guide")
    assert await resolve_root(db_session, world.reader, ref) == ("wiki_page", guide.id)
    outsider = await _user(db_session, "wmg_issues_only")
    await grant(db_session, outsider, world.home, ["view_issues"])
    with pytest.raises(PermissionDeniedError):
        await resolve_root(db_session, outsider, ref)

    await _wiki_off(db_session, world.home)

    for user in (world.reader, world.admin, outsider):
        with pytest.raises(NotFoundError):
            await resolve_root(db_session, user, ref)


# ---------------------------------------------------------------------------
# Link graph: links to missing pages (entity_link_service._Reader._load_broken_scopes)
# ---------------------------------------------------------------------------


async def test_broken_wiki_links_are_hidden_when_the_wiki_is_off(db_session, world):
    root = await issue(db_session, world, world.home, "Asks for a page", "[[Nowhere]]")
    await rebuild(db_session, root)
    graph = await links.get_links(db_session, world.reader, ("issue", root.id))
    assert [(e.target, e.broken) for e in graph.edges] == [(wiki_ref(world.home, "nowhere"), True)]

    await _wiki_off(db_session, world.home)

    assert (await links.get_links(db_session, world.reader, ("issue", root.id))).edges == []
    # A global admin is shown every missing target, as before.
    admin_graph = await links.get_links(db_session, world.admin, ("issue", root.id))
    assert [(e.target, e.broken) for e in admin_graph.edges] == [(wiki_ref(world.home, "nowhere"), True)]


# ---------------------------------------------------------------------------
# Hubs: tags and concepts (entity_link_nodes.HubReader._load_projects)
# ---------------------------------------------------------------------------


async def test_tag_hubs_stop_counting_the_wiki_when_it_is_off(db_session, world):
    wiki_reader = await _user(db_session, "wmg_wiki_only")
    await grant(db_session, wiki_reader, world.home, ["view_wiki"])
    db_session.add(Tag(project_id=world.home.id, name="runbook"))
    await db_session.commit()
    ref = f"tag:{world.home.key}/runbook"
    assert await HubReader(db_session, wiki_reader).wiki_readable(world.home.id)
    assert await resolve_root(db_session, wiki_reader, ref, hubs=True)

    await _wiki_off(db_session, world.home)

    for user in (wiki_reader, world.admin):
        assert not await HubReader(db_session, user).wiki_readable(world.home.id)
    with pytest.raises(NotFoundError):
        await resolve_root(db_session, wiki_reader, ref, hubs=True)


# ---------------------------------------------------------------------------
# Tags on wiki pages (tag_service.TagService._require_wiki)
# ---------------------------------------------------------------------------


async def test_wiki_tags_are_refused_when_the_wiki_is_off(db_session, world):
    tags = TagService()
    await tags.require_read(db_session, world.reader, "wiki", world.home)
    outsider = await _user(db_session, "wmg_tag_outsider")
    await grant(db_session, outsider, world.home, ["view_issues"])
    with pytest.raises(PermissionDeniedError, match="permission to view wiki pages"):
        await tags.require_read(db_session, outsider, "wiki", world.home)

    await _wiki_off(db_session, world.home)

    for user in (world.reader, world.admin, outsider):
        with pytest.raises(PermissionDeniedError, match="Wiki module is not enabled"):
            await tags.require_read(db_session, user, "wiki", world.home)
        with pytest.raises(PermissionDeniedError, match="Wiki module is not enabled"):
            await tags.require_write(db_session, user, "wiki", world.home)
    # Issue tags do not depend on the wiki.
    await tags.require_read(db_session, world.reader, "issue", world.home)


# ---------------------------------------------------------------------------
# MCP wiki tools (wiki_service.WikiService.require_module_enabled)
# ---------------------------------------------------------------------------


async def test_the_mcp_wiki_gate_refuses_when_the_wiki_is_off(db_session, world):
    service = WikiService()
    await service.require_module_enabled(db_session, world.home.id)

    await _wiki_off(db_session, world.home)

    with pytest.raises(PermissionDeniedError, match="Wiki module is not enabled"):
        await service.require_module_enabled(db_session, world.home.id)


# ---------------------------------------------------------------------------
# Concept extraction input (concept_extraction._wiki_enabled)
# ---------------------------------------------------------------------------


async def test_concept_extraction_skips_the_pages_when_the_wiki_is_off(db_session, world):
    await enable(db_session, world.home, world.admin)
    await issue(db_session, world, world.home, "Home issue")
    await page(db_session, world, world.home, "Home page", "Text of the page.")
    await _wiki_off(db_session, world.home)
    model = FakeModel()

    await extract_project(db_session, world.home.id, client=model)

    assert len(model.sent) == 1 and "Home issue" in model.sent[0]


# ---------------------------------------------------------------------------
# Link graph stats (link_graph_admin_service.visible_targets_clause)
# ---------------------------------------------------------------------------


async def test_link_stats_skip_links_into_a_wiki_that_is_off(db_session, world):
    manager = await _user(db_session, "wmg_manager")
    await grant(db_session, manager, world.home, ["manage_project", "view_issues", "view_wiki"])
    await grant(db_session, manager, world.hidden, ["view_issues", "view_wiki"])
    await page(db_session, world, world.hidden, "Other Doc")
    root = await issue(
        db_session, world, world.home, "Points elsewhere", f"[d](/projects/{world.hidden.key}/wiki/other-doc/)"
    )
    await rebuild(db_session, root)
    assert (await project_stats(db_session, manager, world.home.id))["total"] == 1

    await _wiki_off(db_session, world.hidden)

    assert (await project_stats(db_session, manager, world.home.id))["total"] == 0
    # A global admin's counts are never narrowed, as before.
    assert (await project_stats(db_session, world.admin, world.home.id))["total"] == 1


# ---------------------------------------------------------------------------
# REST wiki page route (api/v1/wiki._wiki_module_enabled)
# ---------------------------------------------------------------------------


async def test_rest_wiki_page_status_when_the_wiki_is_off(db_session, world, client: AsyncClient):
    await page(db_session, world, world.home, "Guide")
    url = f"/api/v1/projects/{world.home.key}/wiki/guide/"
    for user in (world.reader, world.admin):
        assert (await client.get(url, headers=_bearer(user))).status_code == 200

    await _wiki_off(db_session, world.home)

    for user in (world.reader, world.admin):
        assert (await client.get(url, headers=_bearer(user))).status_code == 403


async def test_rest_anonymous_wiki_page_status_when_the_wiki_is_off(db_session, world, client: AsyncClient):
    public = ProjectFactory.build(key="WMGPUB", name="WMG Public", is_public=True)
    db_session.add(public)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=public.id, name="wiki"))
    await db_session.commit()
    await page(db_session, world, public, "Open Doc")
    await set_anonymous_permissions(db_session, public, [Permission.VIEW_WIKI], world.admin)
    await set_anonymous_access_enabled(db_session, True, world.admin, confirmed_projects=[public.key])
    await db_session.commit()
    url = f"/api/v1/projects/{public.key}/wiki/open-doc/"
    assert (await client.get(url)).status_code == 200
    missing = (await client.get("/api/v1/projects/WMGNONE/wiki/open-doc/")).status_code

    await _wiki_off(db_session, public)

    resp = await client.get(url)
    assert resp.status_code == missing == 401
