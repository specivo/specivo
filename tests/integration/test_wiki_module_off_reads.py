"""A project whose wiki module is off shows its wiki to nobody, on every read path.

Project A has the wiki module switched off, project B has it on, and the
reader holds ``view_wiki`` in both. Each surface is checked on the response
body: A's page title, slug, a phrase only its body holds and its missing-link
target must all be absent (a count alone would miss a snippet leak), and B's
page must still be there. Admins get the same answer. Switching A's wiki back
on brings its pages back with no reindex.

The MCP search tool is covered in ``test_mcp_search_wiki_module`` (serial).
"""

from __future__ import annotations

import io
import json
import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.attachment_service import AttachmentService
from specivo.services.auth_service import _make_access_token
from specivo.services.link_graph_admin_service import project_stats
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService
from specivo.services.search_engine_service import readable_projects
from specivo.services.search_service import SearchService
from tests.integration.link_graph_helpers import issue, rebuild
from tests.integration.wiki_module_off_helpers import (
    A_SLUG,
    A_TITLE,
    B_PHRASE,
    B_TITLE,
    TERM,
    WikiWorld,
    a_leaks,
    build_wiki_world,
    wiki_off,
    wiki_on,
)

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SEARCH_URL = "/api/v1/search/"
#: The project list's page count of a project with exactly one wiki page.
ONE_WIKI_PAGE = re.compile(r"(?<!\d)1 wiki page(?!s)")


@pytest.fixture
async def ww(db_session: AsyncSession) -> WikiWorld:
    return await build_wiki_world(db_session, "WMR")


def _token(user: User) -> str:
    return _make_access_token(user, get_settings())


def _viewers(ww: WikiWorld) -> tuple[User, User]:
    return ww.world.reader, ww.world.admin


async def _api_search(client: AsyncClient, user: User, **params: str | int) -> tuple[dict, str]:
    resp = await client.get(
        SEARCH_URL, params={"q": TERM, **params}, headers={"Authorization": f"Bearer {_token(user)}"}
    )
    assert resp.status_code == 200, resp.text
    return resp.json(), resp.text


async def _web(client: AsyncClient, user: User, url: str, **params: str) -> tuple[int, str]:
    resp = await client.get(url, params=params, cookies={"access_token": _token(user)})
    return resp.status_code, resp.text


# ---------------------------------------------------------------------------
# Search: REST, every mode
# ---------------------------------------------------------------------------


async def test_keyword_search_hides_the_pages_snippets_and_counts(client, db_session, ww):
    for user in _viewers(ww):
        _, body = await _api_search(client, user, mode="keyword", scope="wiki")
        assert A_TITLE in body and B_TITLE in body

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        for scope in ("all", "wiki"):
            data, body = await _api_search(client, user, mode="keyword", scope=scope)
            assert a_leaks(body) == [], (user.login, scope)
            assert B_TITLE in body and B_PHRASE in body
            assert data["total_count"] == 1, (user.login, scope)
            assert [item["title"] for item in data["items"]] == [B_TITLE]


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_semantic_and_hybrid_search_hide_the_pages(client, db_session, ww, mode):
    for user in _viewers(ww):
        _, body = await _api_search(client, user, mode=mode)
        assert A_TITLE in body, (user.login, mode)

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        data, body = await _api_search(client, user, mode=mode)
        assert a_leaks(body) == [], (user.login, mode)
        assert B_TITLE in body
        assert data["total_count"] == len(data["items"]) == 1, (user.login, mode)


async def test_the_service_counts_exclude_the_switched_off_wiki(db_session, ww):
    await wiki_off(db_session, ww.a)
    service = SearchService()
    for user in _viewers(ww):
        results, total, counts = await service.search(db_session, TERM, user=user)
        assert [r.title for r in results] == [B_TITLE]
        assert total == 1
        assert counts["wiki"] == 1
        semantic, semantic_total, _ = await service.semantic_search(db_session, TERM, user=user)
        assert [r.title for r in semantic] == [B_TITLE]
        assert semantic_total == 1


async def test_expand_brings_no_switched_off_page_back(client, db_session, ww):
    world = ww.world
    linking = await issue(
        db_session, world, ww.b, "Heliotrope checklist", f"Read [the ledger](/projects/{ww.a.key}/wiki/{A_SLUG}/)."
    )
    await rebuild(db_session, linking)

    def neighbours(data: dict) -> str:
        return json.dumps([item.get("links") for item in data["items"]])

    for user in _viewers(ww):
        data, _ = await _api_search(client, user, q="heliotrope", mode="keyword", expand=1)
        assert A_TITLE in neighbours(data), user.login

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        data, body = await _api_search(client, user, q="heliotrope", mode="keyword", expand=1)
        assert [item["title"] for item in data["items"]] == [f"{ww.b.key}-{linking.sequence_number}"]
        assert A_TITLE not in body
        assert A_SLUG not in neighbours(data)


# ---------------------------------------------------------------------------
# Search: the web page
# ---------------------------------------------------------------------------


async def test_the_web_search_page_hides_the_pages(client, db_session, ww):
    await wiki_off(db_session, ww.a)
    for user in _viewers(ww):
        status, body = await _web(client, user, "/search/", q=TERM)
        assert status == 200
        assert a_leaks(body) == [], user.login
        assert B_TITLE in body


# ---------------------------------------------------------------------------
# Dashboard and project pages
# ---------------------------------------------------------------------------


async def test_the_dashboard_lists_no_page_of_the_switched_off_wiki(client, db_session, ww):
    for user in _viewers(ww):
        _, body = await _web(client, user, "/")
        assert A_TITLE in body and B_TITLE in body

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        status, body = await _web(client, user, "/")
        assert status == 200
        assert A_TITLE not in body and A_SLUG not in body, user.login
        assert B_TITLE in body


async def test_project_page_counts_skip_the_switched_off_wiki(client, db_session, ww):
    for user in _viewers(ww):
        _, body = await _web(client, user, "/projects/")
        assert len(ONE_WIKI_PAGE.findall(body)) == 2, user.login

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        stats = await ProjectService().load_project_stats(db_session, [ww.a.id, ww.b.id], reader=user)
        assert stats[ww.a.id]["wiki_page_count"] == 0
        assert stats[ww.b.id]["wiki_page_count"] == 1
        status, body = await _web(client, user, "/projects/")
        assert status == 200
        assert len(ONE_WIKI_PAGE.findall(body)) == 1, user.login


# ---------------------------------------------------------------------------
# Unresolved-links report
# ---------------------------------------------------------------------------


def _unresolved(stats: dict) -> list[str]:
    return [row["target_ref"] for row in stats["top_unresolved"]]


async def test_the_unresolved_links_report_skips_the_switched_off_wiki(client, db_session, ww):
    a_missing = "nowhere-alpha"
    b_missing = "nowhere-beta"
    for user in _viewers(ww):
        assert a_missing in _unresolved(await project_stats(db_session, user, ww.a.id))

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        assert _unresolved(await project_stats(db_session, user, ww.a.id)) == []
        assert _unresolved(await project_stats(db_session, user, ww.b.id)) == [b_missing]
    instance = await project_stats(db_session, ww.world.admin, None)
    assert a_missing not in _unresolved(instance) and b_missing in _unresolved(instance)

    headers = {"Authorization": f"Bearer {_token(ww.world.admin)}"}
    resp = await client.get(f"/api/v1/projects/{ww.a.key}/links/stats/", headers=headers)
    assert resp.status_code == 200, resp.text
    assert "nowhere-alpha" not in resp.text
    resp = await client.get(f"/api/v1/projects/{ww.b.key}/links/stats/", headers=headers)
    assert "nowhere-beta" in resp.text


# ---------------------------------------------------------------------------
# Switching the module back on
# ---------------------------------------------------------------------------


async def test_switching_the_wiki_back_on_shows_the_pages_without_a_reindex(client, db_session, ww):
    await wiki_off(db_session, ww.a)
    for user in _viewers(ww):
        _, body = await _api_search(client, user, mode="keyword")
        assert A_TITLE not in body

    await wiki_on(db_session, ww.a)

    for user in _viewers(ww):
        for mode in ("keyword", "semantic"):
            data, body = await _api_search(client, user, mode=mode)
            assert A_TITLE in body and B_TITLE in body, (user.login, mode)
            assert data["total_count"] == 2
        _, dashboard = await _web(client, user, "/")
        assert A_TITLE in dashboard


# ---------------------------------------------------------------------------
# Other read paths: wiki web pages, wiki attachments, the public sitemap
# ---------------------------------------------------------------------------


async def test_the_wiki_web_pages_refuse_when_the_wiki_is_off(client, db_session, ww):
    await wiki_off(db_session, ww.a)
    for user in _viewers(ww):
        for path in ("", "history/"):
            status, body = await _web(client, user, f"/projects/{ww.a.key}/wiki/{A_SLUG}/{path}")
            assert status == 403, (user.login, path)
            assert a_leaks(body.replace(A_SLUG, "")) == []
        status, _ = await _web(client, user, f"/projects/{ww.a.key}/wiki/pages/")
        assert status == 403
        status, body = await _web(client, user, f"/projects/{ww.b.key}/wiki/{ww.b_page.slug}/")
        assert status == 200 and B_PHRASE in body


async def test_wiki_attachments_and_the_sitemap_follow_the_module(db_session, ww):
    attachments = AttachmentService()
    for user in _viewers(ww):
        assert await attachments.can_view_container(db_session, user, "WikiPage", ww.a_page.id)
    await wiki_off(db_session, ww.a)
    for user in _viewers(ww):
        assert not await attachments.can_view_container(db_session, user, "WikiPage", ww.a_page.id)
        assert await attachments.can_view_container(db_session, user, "WikiPage", ww.b_page.id)

    admin = ww.world.admin
    ww.a.is_public = True
    await db_session.commit()
    await set_anonymous_permissions(db_session, ww.a, [Permission.VIEW_WIKI], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[ww.a.key])
    await db_session.commit()
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None
    assert ww.a.key not in [p.key for p in await readable_projects(db_session, anonymous)]
    await wiki_on(db_session, ww.a)
    assert ww.a.key in [p.key for p in await readable_projects(db_session, anonymous)]


async def test_attachments_of_the_switched_off_wiki_leave_search_and_the_attachment_map(client, db_session, ww):
    admin = ww.world.admin
    headers = {"Authorization": f"Bearer {_token(admin)}"}
    for wiki_page, name in ((ww.a_page, "alpha-marmalade.txt"), (ww.b_page, "beta-harbour.txt")):
        resp = await client.post(
            "/api/v1/attachments/",
            files={"file": (name, io.BytesIO(f"{TERM} attachment body".encode()), "text/plain")},
            data={"container_type": "WikiPage", "container_id": str(wiki_page.id), "description": f"{TERM} file"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
    attachments = AttachmentService()
    for user in _viewers(ww):
        _, body = await _api_search(client, user, mode="keyword", scope="attachments")
        assert "alpha-marmalade.txt" in body, user.login

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        for mode in ("keyword", "semantic", "hybrid"):
            data, body = await _api_search(client, user, mode=mode, scope="attachments")
            assert "alpha-marmalade.txt" not in body and a_leaks(body) == [], (user.login, mode)
        _, body = await _api_search(client, user, mode="keyword", scope="attachments")
        assert "beta-harbour.txt" in body
        assert await attachments.build_project_attachment_map(db_session, ww.a, user) == {}
        assert "beta-harbour.txt" in await attachments.build_project_attachment_map(db_session, ww.b, user)


async def test_tag_usage_counts_skip_the_switched_off_wiki(client, db_session, ww):
    from specivo.models.tag import Tag, TagLink
    from specivo.services.tag_service import TagService

    tag = Tag(project_id=ww.a.id, name="ledger")
    db_session.add(tag)
    await db_session.flush()
    db_session.add(TagLink(tag_id=tag.id, wiki_page_id=ww.a_page.id))
    await db_session.commit()
    for user in _viewers(ww):
        assert [row[2] for row in await TagService().list_with_usage(db_session, ww.a.id, user)] == [1]

    await wiki_off(db_session, ww.a)

    for user in _viewers(ww):
        assert [row[2] for row in await TagService().list_with_usage(db_session, ww.a.id, user)] == [0]
        resp = await client.get(
            f"/api/v1/projects/{ww.a.key}/tags/", headers={"Authorization": f"Bearer {_token(user)}"}
        )
        assert resp.status_code == 200, resp.text
        assert [row["wiki_count"] for row in resp.json()] == [0]
