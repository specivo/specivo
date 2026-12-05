"""``[[KEY:Page]]`` links into another project's wiki, and bare ``wiki:KEY/slug`` mentions.

The world (``link_graph_helpers``): the reader may see ``home`` (issues and
wiki) and nothing of ``hidden``. Here a third project, ``shared``, has a wiki
the reader may read and nothing else.

- The link graph stores ``[[KEY:Page]]`` as a ``wiki_link`` into ``KEY``'s
  wiki (a current key or a retired one, any case); a ``Word:`` that names no
  project stays part of a page title of the own wiki, as before.
- Resolution, rename, trash and restore work across projects, and a resolved
  cross-project link is not counted as unresolved.
- Reads are filtered as for every other link: a hidden or trashed target is
  left out, and a missing one is shown only to readers of that wiki.
- ``resolve_wiki_link_keys`` gives the renderer, per reader, the key each
  written key links under; the pages render accordingly.
- A project whose wiki the reader may not read is indistinguishable from a
  key no project has, on the page and in the graph.
"""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.models.entity_link import EntityLink
from specivo.models.project import EnabledModule, Project, ProjectKeyAlias
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.link_graph_admin_service import project_stats
from specivo.services.wiki_link_keys import resolve_wiki_link_keys
from specivo.services.wiki_service import WikiService
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD
from tests.integration.link_graph_helpers import World, build_world, grant, issue, links, page, rebuild, wiki_ref

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


def _factory(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=db.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "XPW")


@pytest.fixture
async def shared(db_session: AsyncSession, world: World) -> Project:
    """A project whose wiki the reader may read."""
    project = ProjectFactory.build(key="XPWS", name="XPW Shared", is_public=False)
    db_session.add(project)
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="wiki"))
    await db_session.commit()
    await grant(db_session, world.reader, project, ["view_wiki"])
    return project


async def _rows(db: AsyncSession, page_id: int) -> list[tuple]:
    stmt = (
        select(EntityLink.kind, EntityLink.target_project_id, EntityLink.target_ref, EntityLink.target_wiki_page_id)
        .where(EntityLink.source_wiki_page_id == page_id)
        .order_by(EntityLink.id)
        .execution_options(populate_existing=True)
    )
    return [tuple(row) for row in await db.execute(stmt)]


async def _wiki_off(db: AsyncSession, project: Project) -> None:
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki"))
    await db.commit()


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------


class TestStoring:
    async def test_a_key_prefix_links_into_that_projects_wiki(self, db_session, world, shared):
        design = await page(db_session, world, shared, "Service Design")
        source = await page(
            db_session,
            world,
            world.home,
            "Overview",
            f"[[{shared.key}:Service Design]] and [[{shared.key.lower()}: service design|again]]",
        )
        await rebuild(db_session, source)
        assert await _rows(db_session, source.id) == [("wiki_link", shared.id, "service-design", design.id)]

    async def test_an_own_page_with_the_whole_title_is_stored_as_the_second_reading(self, db_session, world, shared):
        """Readers who may not read the key's wiki see that title on the page; the row carries the key's project."""
        design = await page(db_session, world, shared, "Design")
        own = await page(db_session, world, world.home, f"{shared.key}:Design")
        source = await page(db_session, world, world.home, "Pointers", f"[[{shared.key}:Design]]")
        await rebuild(db_session, source)
        stored = (
            await db_session.execute(
                select(EntityLink.target_project_id, EntityLink.target_wiki_page_id, EntityLink.prefix_project_id)
                .where(EntityLink.source_wiki_page_id == source.id)
                .order_by(EntityLink.id)
            )
        ).all()
        assert [tuple(r) for r in stored] == [(shared.id, design.id, None), (world.home.id, own.id, shared.id)]

    async def test_a_word_that_names_no_project_stays_a_title_of_the_own_wiki(self, db_session, world):
        """Kept when the page exists; a broken one is not stored, as a key of an unknown project never is."""
        plans = await page(db_session, world, world.home, "Q3: Plans")
        source = await page(db_session, world, world.home, "Index", "[[Q3: Plans]] [[Note:Draft]] [[Plain Missing]]")
        await rebuild(db_session, source)
        assert plans.slug == "q3-plans"
        assert await _rows(db_session, source.id) == [
            ("wiki_link", world.home.id, "q3-plans", plans.id),
            ("wiki_link", world.home.id, "plain-missing", None),
        ]

    async def test_a_plain_link_to_the_same_slug_is_kept_broken(self, db_session, world):
        """``[[Note:Draft]]`` is dropped when broken, but ``[[NoteDraft]]`` beside it still is a broken link."""
        source = await page(db_session, world, world.home, "Drafts", "[[Note:Draft]] [[NoteDraft]]")
        await rebuild(db_session, source)
        assert await _rows(db_session, source.id) == [("wiki_link", world.home.id, "notedraft", None)]

    async def test_the_own_key_and_a_retired_key_name_their_project(self, db_session, world, shared):
        own = await page(db_session, world, world.home, "Run Book")
        design = await page(db_session, world, shared, "Design")
        db_session.add(ProjectKeyAlias(old_key="XPWOLD", project_id=shared.id, renamed_by_id=world.admin.id))
        await db_session.commit()
        source = await page(
            db_session, world, world.home, "Pointers", f"[[{world.home.key}:Run Book]] [[xpwold:Design]]"
        )
        await rebuild(db_session, source)
        assert await _rows(db_session, source.id) == [
            ("wiki_link", world.home.id, "run-book", own.id),
            ("wiki_link", shared.id, "design", design.id),
        ]

    async def test_a_bare_mention_is_stored_as_a_mention(self, db_session, world, shared):
        design = await page(db_session, world, shared, "Design")
        source = await issue(
            db_session, world, world.home, "Mentions", f"See wiki:{shared.key}/design, not `wiki:{shared.key}/x`."
        )
        await rebuild(db_session, source)
        rows = (
            await db_session.execute(
                select(EntityLink.kind, EntityLink.target_project_id, EntityLink.target_wiki_page_id).where(
                    EntityLink.source_issue_id == source.id
                )
            )
        ).all()
        assert [tuple(r) for r in rows] == [("mention", shared.id, design.id)]


# ---------------------------------------------------------------------------
# Resolution across projects
# ---------------------------------------------------------------------------


class TestResolution:
    async def test_creating_renaming_trashing_and_restoring_the_target(self, db_session, world, shared):
        wiki = WikiService()
        source = await page(db_session, world, world.home, "Index", f"[[{shared.key}:Later Page]]")
        await rebuild(db_session, source)
        assert await _rows(db_session, source.id) == [("wiki_link", shared.id, "later-page", None)]

        later = await page(db_session, world, shared, "Later Page")
        await rebuild(db_session, later)
        assert (await _rows(db_session, source.id))[0][3] == later.id

        draft = await page(db_session, world, shared, "Draft Name")
        to_new = await page(db_session, world, world.home, "Links New", f"[[{shared.key}:Final Name]]")
        await rebuild(db_session, to_new)
        await wiki.rename_page(db_session, draft.id, "Final Name", draft.lock_version, world.admin)
        await db_session.commit()
        await rebuild(db_session, draft)
        assert (await _rows(db_session, to_new.id))[0][3] == draft.id
        to_old = await page(db_session, world, world.home, "Links Old", f"[[{shared.key}:Draft Name]]")
        await rebuild(db_session, to_old)
        assert (await _rows(db_session, to_old.id))[0][3] == draft.id

        await wiki.delete_page(db_session, later.id, world.admin)
        await db_session.commit()
        await rebuild(db_session, later)
        assert (await links.get_links(db_session, world.reader, ("wiki_page", source.id))).edges == []

        await wiki.restore_page(db_session, later.id, project_id=shared.id, actor=world.admin)
        await db_session.commit()
        await rebuild(db_session, later)
        graph = await links.get_links(db_session, world.reader, ("wiki_page", source.id))
        assert [(e.target, e.kind, e.broken) for e in graph.edges] == [
            (wiki_ref(shared, "later-page"), "wiki_link", False)
        ]

    async def test_a_resolved_cross_project_link_is_not_unresolved(self, db_session, world, shared):
        await page(db_session, world, shared, "Design")
        source = await page(
            db_session, world, world.home, "Index", f"[[{shared.key}:Design]] [[{shared.key}:Not Written]]"
        )
        await rebuild(db_session, source)
        stats = await project_stats(db_session, world.admin, world.home.id)
        assert stats["by_kind"] == {"wiki_link": 2}
        assert stats["unresolved"] == 1
        assert stats["top_unresolved"] == [
            {"target_type": "wiki_page", "target_ref": "not-written", "kind": "wiki_link", "count": 1}
        ]

    async def test_the_wiki_graph_keeps_to_its_own_wiki(self, db_session, world, shared):
        await page(db_session, world, shared, "Design")
        local = await page(db_session, world, world.home, "Local")
        source = await page(db_session, world, world.home, "Index", f"[[Local]] [[{shared.key}:Design]]")
        await rebuild(db_session, source)
        wiki = await WikiService().get_wiki(db_session, world.home.id)
        assert wiki is not None
        graph = await links.get_wiki_graph(db_session, wiki.id, world.reader)
        assert [(e["source_page_id"], e["target_page_id"]) for e in graph["edges"]] == [(source.id, local.id)]


# ---------------------------------------------------------------------------
# Reading, per reader
# ---------------------------------------------------------------------------


class TestReading:
    async def test_the_edge_shows_both_ways_for_a_reader_of_both_wikis(self, db_session, world, shared):
        design = await page(db_session, world, shared, "Design")
        source = await page(db_session, world, world.home, "Index", f"[[{shared.key}:Design]]")
        await rebuild(db_session, source)

        out = await links.get_links(db_session, world.reader, ("wiki_page", source.id), direction="out")
        assert [(e.target, e.kind) for e in out.edges] == [(wiki_ref(shared, "design"), "wiki_link")]
        back = await links.get_links(db_session, world.reader, ("wiki_page", design.id), direction="in")
        assert [(e.source, e.kind) for e in back.edges] == [(wiki_ref(world.home, "index"), "wiki_link")]

    async def test_existing_and_missing_hidden_pages_look_the_same(self, db_session, world):
        await page(db_session, world, world.hidden, "Roadmap")
        existing = await page(db_session, world, world.home, "Probe A", f"[[{world.hidden.key}:Roadmap]]")
        missing = await page(db_session, world, world.home, "Probe B", f"[[{world.hidden.key}:No Such Page]]")
        await rebuild(db_session, existing, missing)
        for probe in (existing, missing):
            assert (await links.get_links(db_session, world.reader, ("wiki_page", probe.id))).edges == []
        admin_view = await links.get_links(db_session, world.admin, ("wiki_page", missing.id))
        assert [(e.target, e.broken) for e in admin_view.edges] == [(wiki_ref(world.hidden, "no-such-page"), True)]

    async def test_a_missing_page_shows_as_broken_only_to_readers_of_that_wiki(self, db_session, world, shared):
        source = await page(db_session, world, world.home, "Index", f"[[{shared.key}:Not Yet]]")
        await rebuild(db_session, source)
        graph = await links.get_links(db_session, world.reader, ("wiki_page", source.id))
        assert [(e.target, e.broken) for e in graph.edges] == [(wiki_ref(shared, "not-yet"), True)]

        await _wiki_off(db_session, shared)
        assert (await links.get_links(db_session, world.reader, ("wiki_page", source.id))).edges == []
        stats = await project_stats(db_session, world.reader, world.home.id)
        assert stats["unresolved"] == 0 and stats["top_unresolved"] == []

    async def test_module_off_and_a_limited_key_leave_the_target_out(self, db_session, world, shared):
        await page(db_session, world, shared, "Design")
        source = await page(db_session, world, world.home, "Index", f"[[{shared.key}:Design]]")
        await rebuild(db_session, source)

        with bound_scope(ProjectScope(frozenset({world.home.id}))):
            assert (await links.get_links(db_session, world.admin, ("wiki_page", source.id))).edges == []
        assert len((await links.get_links(db_session, world.admin, ("wiki_page", source.id))).edges) == 1

        await _wiki_off(db_session, shared)
        assert (await links.get_links(db_session, world.reader, ("wiki_page", source.id))).edges == []


# ---------------------------------------------------------------------------
# Keys for the renderer
# ---------------------------------------------------------------------------


class TestWikiLinkKeys:
    async def test_readable_hidden_aliased_and_unknown_keys(self, db_session, world, shared):
        db_session.add_all(
            [
                ProjectKeyAlias(old_key="XPWOLD", project_id=shared.id, renamed_by_id=world.admin.id),
                ProjectKeyAlias(old_key="XPWGONE", project_id=world.hidden.id, renamed_by_id=world.admin.id),
            ]
        )
        await db_session.commit()
        text = (
            f"[[{shared.key.lower()}:A]] [[XPWOLD:B]] [[{world.hidden.key}:C]] [[XPWGONE:D]] [[QZXV:E]] [[Q3: F]]"
            f" wiki:{world.home.key}/g"
        )
        assert await resolve_wiki_link_keys(db_session, world.reader, text) == {
            shared.key: shared.key,
            "XPWOLD": shared.key,
            world.home.key: world.home.key,
        }
        assert await resolve_wiki_link_keys(db_session, world.reader, "[[Plain]]", None, "") == {}

    async def test_module_off_and_a_limited_key_leave_the_key_out(self, db_session, world, shared):
        db_session.add(ProjectKeyAlias(old_key="XPWOLD", project_id=shared.id, renamed_by_id=world.admin.id))
        await db_session.commit()
        text = "[[XPWOLD:Design]]"
        assert await resolve_wiki_link_keys(db_session, world.admin, text) == {"XPWOLD": shared.key}
        with bound_scope(ProjectScope(frozenset({world.home.id}))):
            assert await resolve_wiki_link_keys(db_session, world.admin, text) == {}
        assert await resolve_wiki_link_keys(db_session, world.reader, text) == {"XPWOLD": shared.key}
        await _wiki_off(db_session, shared)
        assert await resolve_wiki_link_keys(db_session, world.reader, text) == {}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


async def _cookie(client: AsyncClient, login: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"access_token": resp.json()["access_token"]}


class TestPages:
    async def test_the_wiki_page_links_by_what_the_reader_may_read(self, client, db_session, world, shared):
        await page(db_session, world, shared, "Design")
        await page(db_session, world, world.hidden, "Roadmap")
        await page(
            db_session,
            world,
            world.home,
            "Index",
            f"[[{shared.key}:Design]] [[{world.hidden.key}:Roadmap|r1]] [[{world.hidden.key}:No Page|r2]]"
            f" [[Q3: Plans]] wiki:{shared.key}/design",
        )
        cookies = await _cookie(client, world.reader.login)
        resp = await client.get(f"/projects/{world.home.key}/wiki/index/", cookies=cookies)
        assert resp.status_code == 200, resp.text
        html = resp.text
        assert html.count(f'href="/projects/{shared.key}/wiki/design/"') == 2
        # A wiki the reader may not read: a title of the own wiki, as for a key no project has.
        hidden = world.hidden.key.lower()
        assert f'href="/projects/{world.home.key}/wiki/{hidden}roadmap/"' in html
        assert f'href="/projects/{world.home.key}/wiki/{hidden}no-page/"' in html
        assert f'href="/projects/{world.home.key}/wiki/q3-plans/"' in html
        assert f"/projects/{world.hidden.key}/" not in html

    async def test_the_issue_page_and_the_preview_link_across_projects(self, client, db_session, world, shared):
        await page(db_session, world, shared, "Design")
        text = f"[[{shared.key}:Design]]"
        root = await issue(db_session, world, world.home, "Root", text)
        cookies = await _cookie(client, world.reader.login)
        resp = await client.get(f"/issue/{root.display_key}/", cookies=cookies)
        assert resp.status_code == 200, resp.text
        assert f'href="/projects/{shared.key}/wiki/design/"' in resp.text

        resp = await client.post(
            "/api/v1/markdown/preview/",
            json={"text": text, "context": "wiki", "project_key": world.home.key},
            headers={"Authorization": f"Bearer {cookies['access_token']}"},
        )
        assert resp.status_code == 200, resp.text
        assert f'href="/projects/{shared.key}/wiki/design/"' in resp.json()["html"]


class TestHiddenIsUnknown:
    """An unreadable project and a key no project has give the reader byte-identical answers."""

    UNKNOWN = "XPWQ"  # as long as the hidden key (XPWX), so the texts differ only in the key

    def _masked(self, text: str, key: str) -> str:
        return text.replace(key, "KEY").replace(key.lower(), "key")

    async def test_rendered_pages_are_identical(self, client, db_session, world):
        assert len(self.UNKNOWN) == len(world.hidden.key)
        await page(db_session, world, world.hidden, "Roadmap")
        body = "[[{k}:Roadmap]] [[{k}:Roadmap|the plan]] [[{k}:No Page]] wiki:{k}/roadmap"
        await page(db_session, world, world.home, "Probe", body.format(k=world.hidden.key))
        await page(db_session, world, world.home, "Probe Two", body.format(k=self.UNKNOWN))
        cookies = await _cookie(client, world.reader.login)
        token = {"Authorization": f"Bearer {cookies['access_token']}"}

        previews = []
        for key in (world.hidden.key, self.UNKNOWN):
            resp = await client.post(
                "/api/v1/markdown/preview/",
                json={"text": body.format(k=key), "context": "wiki", "project_key": world.home.key},
                headers=token,
            )
            assert resp.status_code == 200, resp.text
            previews.append(self._masked(resp.json()["html"], key))
        assert previews[0] == previews[1]
        assert f"/projects/{world.home.key}/wiki/keyroadmap/" in previews[0]

        pages = []
        for key, slug in ((world.hidden.key, "probe"), (self.UNKNOWN, "probe-two")):
            resp = await client.get(f"/projects/{world.home.key}/wiki/{slug}/", cookies=cookies)
            assert resp.status_code == 200, resp.text
            start = resp.text.index('class="wiki-content"')
            pages.append(self._masked(resp.text[start : resp.text.index("</div>", start)], key))
        assert pages[0] == pages[1]

    UNKNOWN_LONG = "XPVQQ"  # as long as the hidden keys of the two-world tests (XPV?X)

    async def _compare(self, db: AsyncSession, prefixes: tuple[str, str], scenario: dict) -> tuple:
        """Two worlds: one writes its hidden project's key, the other a key no project has; same answers."""
        hidden_world = await build_world(db, prefixes[0])
        unknown_world = await build_world(db, prefixes[1])
        assert len(hidden_world.hidden.key) == len(self.UNKNOWN_LONG)
        answers = [
            await self._graph_answers(db, hidden_world, hidden_world.hidden.key, **scenario),
            await self._graph_answers(db, unknown_world, self.UNKNOWN_LONG, **scenario),
        ]
        assert answers[0] == answers[1]
        return answers[0]

    async def test_the_link_graph_is_identical(self, db_session):
        """With an own page under the whole text (one live, one trashed), every read gives the same answer."""
        answer = await self._compare(
            db_session,
            ("XPVA", "XPVB"),
            {
                "body": "[[{k}:Roadmap]] [[{k}:Gone]] [[{k}:No Page]] wiki:{k}/roadmap wiki:{k}/no-page",
                "own_titles": ["{k}:Roadmap", "{k}:Gone"],
                "hidden_titles": ["Roadmap", "Gone"],
                "trash": 1,
            },
        )
        # The link to the trashed own page is left out like any link to a page in the trash.
        assert answer[0] == [("wiki_link", "wiki:HOME/OWN0", False, None)]
        assert answer[1] == [[("wiki_link", "wiki:HOME/PROBE")], []]

    async def test_colliding_titles_keep_the_first_label(self, db_session):
        """``[[K:Page|first]]`` and ``[[KPAG:e|second]]`` name one own page; the label kept is the first."""
        answer = await self._compare(
            db_session,
            ("XPVC", "XPVD"),
            {
                "body": "[[{k}:Page|first]] [[{k}PAG:e|second]]",
                "own_titles": ["{k}Page"],
                "hidden_titles": ["Page"],
            },
        )
        assert answer[0] == [("wiki_link", "wiki:HOME/OWN0", False, "first")]

    async def test_the_link_cap_counts_links_as_written(self, db_session, monkeypatch):
        """A key's project makes more rows than an unknown key, but takes no more of the cap."""
        monkeypatch.setattr("specivo.services.entity_link_service.ENTITY_LINKS_MAX_PER_SOURCE", 4)
        answer = await self._compare(
            db_session,
            ("XPVE", "XPVF"),
            {
                "body": "[[{k}:Plan]] [[Alpha]] [[Beta]] [[Delta]] [[Over The Cap]] XPVZZ-1",
                "own_titles": ["{k}:Plan"],
                "hidden_titles": ["Plan"],
            },
        )
        assert [edge[1] for edge in answer[0]] == [
            "wiki:HOME/OWN0",
            "wiki:HOME/alpha",
            "wiki:HOME/beta",
            "wiki:HOME/delta",
        ]

    async def test_a_deleted_key_project_leaves_the_own_title(self, db_session):
        """Once the key's project is deleted, the own-wiki reading is shown to all, like an unknown key's."""
        answer = await self._compare(
            db_session,
            ("XPVG", "XPVH"),
            {
                "body": "[[{k}:Roadmap]]",
                "own_titles": ["{k}:Roadmap"],
                "hidden_titles": ["Roadmap"],
                "delete_hidden": True,
            },
        )
        assert answer[0] == [("wiki_link", "wiki:HOME/OWN0", False, None)]

    @pytest.mark.parametrize(
        ("prefixes", "body", "label"),
        [
            (("XPVI", "XPVJ"), "[[{k}PAG:e|second]] [[{k}:Page|first]]", "second"),
            (("XPVK", "XPVL"), "[[{k}:Page|first]] [[{k}Page|plain]]", "plain"),
        ],
        ids=["reverse-order", "plain-after-prefixed"],
    )
    async def test_other_collisions_keep_the_same_row(self, db_session, prefixes, body, label):
        answer = await self._compare(
            db_session, prefixes, {"body": body, "own_titles": ["{k}Page"], "hidden_titles": ["Page"]}
        )
        assert answer[0] == [("wiki_link", "wiki:HOME/OWN0", False, label)]

    async def test_a_reader_of_the_key_wiki_keeps_a_title_another_text_names(self, db_session):
        """Merged with an unknown key's reading, the own page stays for a reader who may read the key's wiki."""
        world = await build_world(db_session, "XPVM")
        await grant(db_session, world.reader, world.hidden, ["view_wiki"])
        key = world.hidden.key
        await page(db_session, world, world.hidden, "Page")
        own = await page(db_session, world, world.home, f"{key}Page")
        probe = await page(db_session, world, world.home, "Probe", f"[[{key}:Page|first]] [[{key}PAG:e|second]]")
        await rebuild(db_session, probe)
        out = await links.get_links(db_session, world.reader, ("wiki_page", probe.id), direction="out")
        assert [e.target for e in out.edges] == [wiki_ref(world.hidden, "page"), wiki_ref(world.home, own.slug)]

    async def test_issue_refs_take_the_cap_as_written(self, db_session, monkeypatch):
        """``KEY-1`` of a hidden project makes a row, of an unknown key none; both take one place of the cap."""
        monkeypatch.setattr("specivo.services.entity_link_service.ENTITY_LINKS_MAX_PER_SOURCE", 4)
        answers = []
        for prefix, hidden in (("XPVN", True), ("XPVO", False)):
            world = await build_world(db_session, prefix)
            key = world.hidden.key if hidden else self.UNKNOWN_LONG
            if hidden:
                for n in (1, 2):
                    await issue(db_session, world, world.hidden, f"Hidden {n}")
            first = await issue(db_session, world, world.home, "Visible one")
            second = await issue(db_session, world, world.home, "Visible two")
            probe = await page(
                db_session,
                world,
                world.home,
                "Probe",
                f"[[Alpha]] [[alpha|again]] {key}-1 {key}-2 {first.display_key} {second.display_key}",
            )
            await rebuild(db_session, probe)
            out = await links.get_links(db_session, world.reader, ("wiki_page", probe.id), direction="out")
            answers.append([(e.kind, e.target.replace(world.home.key, "HOME")) for e in out.edges])
        assert answers[0] == answers[1]
        assert answers[0] == [("wiki_link", "wiki:HOME/alpha"), ("mention", "HOME-1")]

    async def test_path_search_caps_the_same(self, db_session, monkeypatch):
        """Links into a hidden project take none of the path search's row cap, like a key no project has."""
        monkeypatch.setattr("specivo.services.entity_link_query.ENTITY_LINKS_PATH_NODE_BUDGET", 4)
        from specivo.services.entity_link_query import find_path

        answers = []
        for prefix, hidden in (("XPVP", True), ("XPVR", False)):
            world = await build_world(db_session, prefix)
            key = world.hidden.key if hidden else self.UNKNOWN_LONG
            if hidden:
                for title in ("A", "B", "C"):
                    await page(db_session, world, world.hidden, title)
            island = await page(db_session, world, world.home, "Island")
            probe = await page(db_session, world, world.home, "Probe", f"[[{key}:A]] [[{key}:B]] [[{key}:C]]")
            await rebuild(db_session, probe)
            path = await find_path(db_session, world.reader, ("wiki_page", probe.id), ("wiki_page", island.id))
            answers.append(self._masked(str(path.as_dict()).replace(world.home.key, "HOME"), key))
        assert answers[0] == answers[1]
        assert "no_path" in answers[0]

    async def test_path_search_caps_a_private_issue_like_a_missing_one(self, db_session, monkeypatch):
        """A ref to a private issue and one to a missing issue of a readable project take the cap alike."""
        monkeypatch.setattr("specivo.services.entity_link_query.ENTITY_LINKS_PATH_NODE_BUDGET", 4)
        from specivo.services.entity_link_query import find_path

        answers = []
        for prefix, private in (("XPVS", True), ("XPVT", False)):
            world = await build_world(db_session, prefix)
            if private:
                for n in (1, 2, 3):
                    await issue(db_session, world, world.home, f"Private {n}", private=True)
            island = await page(db_session, world, world.home, "Island")
            key = world.home.key
            probe = await page(db_session, world, world.home, "Probe", f"{key}-1 {key}-2 {key}-3")
            await rebuild(db_session, probe)
            path = await find_path(db_session, world.reader, ("wiki_page", probe.id), ("wiki_page", island.id))
            answers.append(str(path.as_dict()).replace(key, "HOME"))
        assert answers[0] == answers[1]

    async def _graph_answers(
        self,
        db: AsyncSession,
        world: World,
        key: str,
        *,
        body: str,
        own_titles: list[str],
        hidden_titles: list[str],
        trash: int | None = None,
        delete_hidden: bool = False,
    ) -> tuple:
        """Everything the reader may ask the graph about a probe linking ``[[key:...]]``, ids and keys masked."""
        from specivo.mcp.tools import _get_links, _read_wiki
        from specivo.services.entity_link_query import find_path
        from specivo.services.link_graph_admin_service import last_result, run_full_rebuild

        if key == world.hidden.key:
            for title in hidden_titles:
                await page(db, world, world.hidden, title)
        owns = [await page(db, world, world.home, title.format(k=key)) for title in own_titles]
        probe = await page(db, world, world.home, "Probe", body.format(k=key))
        await rebuild(db, probe)
        if trash is not None:
            await WikiService().delete_page(db, owns[trash].id, world.admin)
            await db.commit()
        if delete_hidden and key == world.hidden.key:
            await db.execute(delete(Project).where(Project.id == world.hidden.id))
            await db.commit()

        slugs = [(own.slug, f"OWN{i}") for i, own in enumerate(owns)] + [(probe.slug, "PROBE")]

        def mask(text: object) -> str:
            text = str(text)
            for slug, name in slugs:
                text = text.replace(f"/{slug}", f"/{name}").replace(f"'{slug}'", f"'{name}'")
            text = text.replace(world.home.key, "HOME").replace(world.home.name, "HOME")
            # Edge ids and the authors of the texts differ between the two worlds.
            text = re.sub(r"\b(link|relation|mention):\d+", r"\1:N", text)
            text = text.replace(world.admin.login, "ADMIN").replace(world.reader.login, "READER")
            for i, own in enumerate(owns):
                text = text.replace(own.title, f"OWN{i}")
            return self._masked(text, key)

        reader = world.reader
        live = [own for i, own in enumerate(owns) if i != trash]
        out = await links.get_links(db, reader, ("wiki_page", probe.id), direction="out")
        incoming = [await links.get_links(db, reader, ("wiki_page", own.id), direction="in") for own in owns]
        stats = await project_stats(db, reader, world.home.id)
        wiki = await WikiService().get_wiki(db, world.home.id)
        assert wiki is not None
        graph = await links.get_wiki_graph(db, wiki.id, reader)
        project_graph = await links.get_project_graph(db, reader, world.home.id)
        paths = [
            (await find_path(db, reader, ("wiki_page", probe.id), ("wiki_page", own.id))).as_dict() for own in live
        ]
        await run_full_rebuild(_factory(db), world.home.id, triggered_by="test")
        result = await last_result(db, world.home.id)
        assert result is not None
        return (
            [(e.kind, mask(e.target), e.broken, e.label) for e in out.edges],
            [[(e.kind, mask(e.source)) for e in graph_in.edges] for graph_in in incoming],
            mask(await _get_links(db, reader, wiki_ref(world.home, probe.slug))),
            [mask(await _get_links(db, reader, wiki_ref(world.home, own.slug))) for own in live],
            mask(await _read_wiki(db, reader, world.home.key, probe.slug, metadata_only=True)),
            [mask(await _read_wiki(db, reader, world.home.key, own.slug, metadata_only=True)) for own in live],
            {k: v for k, v in stats.items() if k not in ("last_update", "last_rebuild", "links_rebuilt_at")},
            sorted(
                (e["source_page_id"] == probe.id, mask(e["target_slug"]), e["is_broken"], e["display_text"])
                for e in graph["edges"]
            ),
            sorted(mask((e.source, e.target, e.kind, e.label)) for e in project_graph.edges),
            [mask(path) for path in paths],
            {k: result[k] for k in ("status", "sources", "failed", "edges", "unresolved")},
        )

    async def test_a_reader_of_the_key_wiki_sees_only_the_cross_project_link(self, db_session, world, shared):
        design = await page(db_session, world, shared, "Design")
        own = await page(db_session, world, world.home, f"{shared.key}:Design")
        source = await page(db_session, world, world.home, "Pointers", f"[[{shared.key}:Design]]")
        await rebuild(db_session, source)
        out = await links.get_links(db_session, world.reader, ("wiki_page", source.id), direction="out")
        assert [e.target for e in out.edges if e.kind == "wiki_link"] == [wiki_ref(shared, design.slug)]
        incoming = await links.get_links(db_session, world.reader, ("wiki_page", own.id), direction="in")
        assert [e for e in incoming.edges if e.kind == "wiki_link"] == []
        wiki = await WikiService().get_wiki(db_session, world.home.id)
        assert wiki is not None
        graph = await links.get_wiki_graph(db_session, wiki.id, world.reader)
        assert graph["edges"] == []
        stats = await project_stats(db_session, world.reader, world.home.id)
        assert stats["by_kind"] == {"wiki_link": 1}
