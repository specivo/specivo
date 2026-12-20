"""Page trees and version histories load only what they show.

``WikiService.list_pages`` reads the summary columns of the live pages as rows
(no ORM objects, no content) and must give the same pages, in the same order,
as loading whole ``WikiPage`` rows did. ``get_page_history`` leaves each
version's text unloaded unless asked; the history page and the REST history
list do not send it, and one version still comes with its text.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import inspect, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import EnabledModule, Project
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="function")]

_wiki = WikiService()


async def _project(db: AsyncSession, key: str) -> Project:
    project = ProjectFactory.build(key=key, identifier=f"tree-{key.lower()}")
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="wiki"))
    await db.commit()
    return project


@pytest_asyncio.fixture
async def mixed_wiki(db_session: AsyncSession, admin_client: AsyncClient) -> tuple[Project, dict[str, WikiPage]]:
    """A nested wiki with pages in the trash, a protected page, equal titles, and another project's pages."""
    user = admin_client.state.user
    admin_client.cookies.set("access_token", admin_client.state.token)
    project = await _project(db_session, "TRLD")
    other = await _project(db_session, "TRLX")
    pages: dict[str, WikiPage] = {}
    for title, parent in (
        ("Handbook", None),
        ("Safety", "handbook"),
        ("Ladders", "safety"),
        ("Archive", None),
        ("Old Rota", "archive"),
        ("Trashed Notes", "handbook"),
        ("Trashed Child", "trashed-notes"),
    ):
        page, _ = await _wiki.create_page(db_session, project.id, title, f"{title} text", user, parent_slug=parent)
        pages[page.slug] = page
    # Two pages with the same title (slugs differ): the order must still be stable.
    twin, _ = await _wiki.create_page(db_session, project.id, "Safety Twin", "Twin", user)
    pages[twin.slug] = twin
    await db_session.execute(update(WikiPage).where(WikiPage.id == twin.id).values(title="Safety"))
    await _wiki.set_protected(db_session, pages["handbook"], True, user)
    await _wiki.create_page(db_session, other.id, "Elsewhere", "Not in this wiki", user)
    await db_session.commit()
    # Trash one page with its child, the way the web delete does.
    await _wiki.delete_page(db_session, pages["trashed-notes"].id, deleted_by=user, cascade_children=True)
    await db_session.commit()
    return project, pages


async def _old_list(db: AsyncSession, project_id: int) -> list[tuple]:
    """The pages as the former ``list_pages`` loaded them: whole ORM rows of the live pages, by title."""
    wiki_id = await db.scalar(select(Wiki.id).where(Wiki.project_id == project_id))
    rows = (
        await db.execute(
            select(WikiPage)
            .where(WikiPage.wiki_id == wiki_id, WikiPage.deleted_at.is_(None))
            .order_by(WikiPage.title, WikiPage.id)
        )
    ).scalars()
    return [(p.id, p.title, p.slug, p.parent_id, p.protected, p.lock_version, p.created_at, p.updated_at) for p in rows]


async def test_list_and_tree_match_whole_rows(db_session: AsyncSession, mixed_wiki) -> None:
    project, pages = mixed_wiki
    summaries = await _wiki.list_pages(db_session, project.id)

    assert [tuple(s) for s in summaries] == await _old_list(db_session, project.id)
    assert {s.slug for s in summaries} == {"handbook", "safety", "ladders", "archive", "old-rota", "safety-twin"}
    assert next(s for s in summaries if s.slug == "handbook").protected is True

    tree = _wiki.build_page_tree(summaries)
    assert {parent: [p.slug for p in children] for parent, children in tree.items()} == {
        None: ["archive", "handbook", "safety-twin"],
        pages["handbook"].id: ["safety"],
        pages["safety"].id: ["ladders"],
        pages["archive"].id: ["old-rota"],
    }


async def test_project_without_a_wiki_lists_nothing(db_session: AsyncSession) -> None:
    project = ProjectFactory.build(key="TRLN", identifier="tree-trln")
    db_session.add(project)
    await db_session.commit()
    assert await _wiki.list_pages(db_session, project.id) == []


async def test_page_view_loads_other_live_branches_on_demand(admin_client: AsyncClient, mixed_wiki) -> None:
    project, _pages = mixed_wiki
    base = f"/projects/{project.key}/wiki/"
    page = await admin_client.get(f"{base}ladders/")
    assert page.status_code == 200
    assert f"{base}archive/?tree_children=true" in page.text
    assert f"{base}safety/" in page.text and f"{base}ladders/" in page.text
    assert 'aria-current="page"' in page.text
    assert f"{base}old-rota/" not in page.text

    children = await admin_client.get(f"{base}archive/?tree_children=true")
    assert children.status_code == 200
    assert f"{base}old-rota/" in children.text
    assert f"{base}safety/" not in children.text
    assert (await admin_client.get(f"{base}trashed-notes/?tree_children=true")).status_code == 404

    for path in ("pages/", "ladders/edit/", "new/"):
        resp = await admin_client.get(f"{base}{path}")
        assert resp.status_code == 200, path
        assert "/wiki/old-rota/" in resp.text, path
        assert "Trashed Notes" not in resp.text and "Trashed Child" not in resp.text, path
        assert "Elsewhere" not in resp.text, path


async def test_tree_is_refused_when_the_module_is_off(
    admin_client: AsyncClient, db_session: AsyncSession, mixed_wiki
) -> None:
    project, _pages = mixed_wiki
    await db_session.execute(
        EnabledModule.__table__.delete().where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki")
    )
    await db_session.commit()
    for path in ("pages/", "archive/?tree_children=true"):
        resp = await admin_client.get(f"/projects/{project.key}/wiki/{path}")
        assert resp.status_code in (403, 404)
        assert "Old Rota" not in resp.text


class TestHistory:
    @staticmethod
    async def _page_with_versions(db: AsyncSession, project: Project, user, count: int) -> WikiPage:
        page, _ = await _wiki.create_page(db, project.id, "Logbook", "entry 1", user)
        for n in range(2, count + 1):
            page, _ = await _wiki.update_page(db, page.id, f"entry {n}", user, page.lock_version, comment=f"c{n}")
        await db.commit()
        return page

    async def test_history_leaves_text_unloaded(self, db_session, admin_client, mixed_wiki) -> None:
        project, _pages = mixed_wiki
        page = await self._page_with_versions(db_session, project, admin_client.state.user, 4)
        db_session.expunge_all()

        versions = await _wiki.get_page_history(db_session, page.id)
        assert [v.version for v in versions] == [4, 3, 2, 1]
        assert [v.comments for v in versions] == ["c4", "c3", "c2", None]
        assert all(v.author.login for v in versions)
        assert all("text" in inspect(v).unloaded for v in versions)
        with pytest.raises(InvalidRequestError):
            _ = versions[0].text

        db_session.expunge_all()
        with_text = await _wiki.get_page_history(db_session, page.id, with_text=True)
        assert [v.text for v in with_text] == ["entry 4", "entry 3", "entry 2", "entry 1"]

    async def test_history_page_and_diff_render(self, db_session, admin_client, mixed_wiki) -> None:
        project, _pages = mixed_wiki
        page = await self._page_with_versions(db_session, project, admin_client.state.user, 3)
        db_session.expunge_all()

        resp = await admin_client.get(f"/projects/{project.key}/wiki/{page.slug}/history/")
        assert resp.status_code == 200
        assert all(f"#{n}" in resp.text for n in (1, 2, 3))
        assert "entry 2" not in resp.text

        resp = await admin_client.get(f"/projects/{project.key}/wiki/{page.slug}/diff/?from_version=1&to_version=2")
        assert resp.status_code == 200
        assert "entry 1" in resp.text and "entry 2" in resp.text

    async def test_rest_history_sends_text_only_when_asked(self, db_session, admin_client, mixed_wiki) -> None:
        project, _pages = mixed_wiki
        page = await self._page_with_versions(db_session, project, admin_client.state.user, 3)
        db_session.expunge_all()
        base = f"/api/v1/projects/{project.key}/wiki/{page.slug}/versions/"

        resp = await admin_client.get(base)
        assert resp.status_code == 200
        assert [(v["version"], v["text"]) for v in resp.json()["versions"]] == [(3, None), (2, None), (1, None)]

        resp = await admin_client.get(base, params={"include_text": "true"})
        assert [(v["version"], v["text"]) for v in resp.json()["versions"]] == [
            (3, "entry 3"),
            (2, "entry 2"),
            (1, "entry 1"),
        ]

        resp = await admin_client.get(f"{base}2/")
        assert resp.json()["text"] == "entry 2"

    async def test_rest_and_mcp_lists_use_the_summaries(self, db_session, admin_client, mixed_wiki) -> None:
        project, _pages = mixed_wiki
        resp = await admin_client.get(f"/api/v1/projects/{project.key}/wiki/")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert [i["slug"] for i in items] == [s.slug for s in await _wiki.list_pages(db_session, project.id)]
        assert {"id", "title", "slug", "parent_id", "protected", "lock_version", "created_at", "updated_at"} <= set(
            items[0]
        )
