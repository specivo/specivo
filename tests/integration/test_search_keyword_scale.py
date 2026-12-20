"""Keyword search at scale: language branches, capped counts, current wiki versions, chunk projects.

Built on the decision log's world (``decision_world``): project ``<P>``
(English, the instance default), ``<P>B`` (switched to the ``simple``
configuration here, which neither stems nor drops stop words) and ``<P>H``
(hidden). ``scoped`` reads ``<P>`` and ``<P>B``, ``reader`` only ``<P>``,
``outsider`` nothing, ``admin`` everything.

- Each project is searched with its own language: ``running`` is the lexeme
  ``run`` in ``<P>`` and ``running`` in ``<P>B``; a global or multi-project
  search finds both, ``run`` only the English one.
- Counts stop at 1000 and read ``1000+`` in the service, REST, MCP and the
  web page; a rare word is still counted exactly.
- Wiki search reads the current version of a page only, and history,
  restore and version reads still see every version.
- Comment chunks carry their project and follow their issue to another project;
  a project-limited API key judges a comment by its issue's project now, even
  if the chunk's copy lagged behind.
- Visibility is unchanged inside a language branch: private issues and
  hidden projects stay out of results and counts.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import SEARCH_COUNT_CAP
from specivo.mcp.tools.search import _search as mcp_search
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.search import SearchChunk, SearchSource
from specivo.models.tag import Tag
from specivo.models.wiki import Wiki, WikiContent
from specivo.services import search_keyword
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.search_reindex_service import reindex_fts
from specivo.services.search_service import SearchService
from specivo.services.wiki_service import WikiService
from tests.integration.decision_world import World, _issue, build_world, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_svc = SearchService()
_wiki = WikiService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "SKS")
    # <P>B searches and indexes with the 'simple' configuration from now on.
    w.other.fts_language = "simple"
    await db_session.flush()
    await reindex_fts(db_session, project_id=w.other.id)
    return w


def _ids(w: World) -> tuple[int, int, int]:
    issue = w.issues["open"]
    return issue.tracker_id, issue.status_id, issue.priority_id


async def _search(db: AsyncSession, w: World, who: str, query: str, **kwargs: Any) -> tuple:
    return await _svc.search(db, query, user=w.user(who), **kwargs)


def _hits(results: list, result_type: str = "issue") -> set[str]:
    return {r.title if result_type != "wiki" else r.subtitle for r in results if r.result_type == result_type}


async def _page(db: AsyncSession, project: Project, title: str, text_: str, author: Any) -> Any:
    if (await db.scalar(select(Wiki).where(Wiki.project_id == project.id))) is None:
        db.add(Wiki(project_id=project.id))
        await db.flush()
    page, _content = await _wiki.create_page(db, project.id, title, text_, author)
    return page


# ---------------------------------------------------------------------------
# One tsquery per language
# ---------------------------------------------------------------------------


@pytest.fixture
async def running(db_session: AsyncSession, world: World) -> World:
    w = world
    manager = w.user("manager")
    await _issue(db_session, w.project, 10, manager, _ids(w), subject="Running the nightly migrations")
    await _issue(db_session, w.other, 10, w.user("scoped"), _ids(w), subject="Running the nightly migrations")
    await _issue(db_session, w.other, 11, manager, _ids(w), subject="Running the secret migrations", is_private=True)
    await _issue(db_session, w.hidden, 10, manager, _ids(w), subject="Running the hidden migrations")
    await _page(db_session, w.other, "Runbook", "Running backups every night.", manager)
    await db_session.flush()
    return w


async def test_each_project_is_searched_with_its_own_language(db_session: AsyncSession, running: World) -> None:
    w = running
    p, b, h = w.project.key, w.other.key, w.hidden.key
    results, total, counts = await _search(db_session, w, "admin", "running", scope="issues")
    assert _hits(results) == {f"{p}-10", f"{b}-10", f"{b}-11", f"{h}-10"}
    assert (total, counts["issues"]) == (4, 4)
    # 'run' is the English stem: the 'simple' project holds the word as written.
    results, _total, _counts = await _search(db_session, w, "admin", "run", scope="issues")
    assert _hits(results) == {f"{p}-10", f"{h}-10"}
    # 'the' is an English stop word, a lexeme in the 'simple' project.
    results, _total, _counts = await _search(db_session, w, "admin", "the nightly", scope="issues")
    assert _hits(results) == {f"{p}-10", f"{b}-10"}

    one, _total, _counts = await _search(db_session, w, "admin", "running", scope="issues", project_id=w.other.id)
    assert _hits(one) == {f"{b}-10", f"{b}-11"}
    none, total, _counts = await _search(db_session, w, "admin", "run", scope="issues", project_id=w.other.id)
    assert (none, total) == ([], 0)
    both, _total, _counts = await _search(
        db_session, w, "admin", "running", scope="issues", project_ids=[w.project.id, w.other.id]
    )
    assert _hits(both) == {f"{p}-10", f"{b}-10", f"{b}-11"}

    # The wiki of the 'simple' project, in the same statement as the English issues.
    results, _total, counts = await _search(db_session, w, "admin", "running")
    assert _hits(results, "wiki") == {"runbook"}
    assert counts["wiki"] == 1
    assert counts["all"] == counts["issues"] + counts["wiki"] + counts["comments"]


async def test_language_branches_keep_visibility(db_session: AsyncSession, running: World) -> None:
    w = running
    p, b = w.project.key, w.other.key
    results, total, counts = await _search(db_session, w, "scoped", "running", scope="issues")
    # The private issue of <P>B is not theirs; <P>H is hidden from them.
    assert _hits(results) == {f"{p}-10", f"{b}-10"}
    assert (total, counts["issues"]) == (2, 2)
    results, total, counts = await _search(db_session, w, "reader", "running")
    assert _hits(results) == {f"{p}-10"}
    assert (_hits(results, "wiki"), counts["wiki"]) == (set(), 0)
    results, total, counts = await _search(db_session, w, "outsider", "running")
    assert (results, total, counts["all"]) == ([], 0, 0)


async def test_a_reference_only_query_needs_no_language(db_session: AsyncSession, running: World) -> None:
    w = running
    target = f"{w.project.key}-10"
    await _issue(db_session, w.other, 12, w.user("scoped"), _ids(w), subject=f"Follow-up of {target}")
    await db_session.flush()
    results, _total, _counts = await _search(db_session, w, "admin", target, scope="issues")
    # The issue itself is pinned first; the mention in the 'simple' project matches the reference lexeme.
    assert [r.title for r in results][:1] == [target]
    assert f"{w.other.key}-12" in _hits(results)


async def test_the_language_lookup_agrees_with_the_index_side(db_session: AsyncSession, world: World) -> None:
    """The plain-SQL language of a project is what ``specivo_fts_config`` (the index triggers) gives it."""
    w = world
    w.project.fts_language = ""
    w.hidden.fts_language = "no_such_configuration"
    await db_session.flush()
    compare = text(
        f"SELECT p.id, CAST(specivo_fts_config(p.id) AS oid) AS fn, {search_keyword.PROJECT_FTS_CONFIG_SQL} AS sql"
        " FROM projects p WHERE p.id = ANY(:ids)"
    )
    ids = [w.project.id, w.other.id, w.hidden.id]
    for default in (None, "simple", "no_such_configuration", ""):
        await db_session.execute(text("DELETE FROM settings WHERE key = 'search_fts_language'"))
        if default is not None:
            await db_session.execute(
                text(
                    "INSERT INTO settings (key, value, created_at, updated_at)"
                    " VALUES ('search_fts_language', :v, now(), now())"
                ),
                {"v": default},
            )
        rows = (await db_session.execute(compare, {"ids": ids})).all()
        assert len(rows) == 3
        assert all(row.fn == row.sql for row in rows), (default, rows)


async def test_a_reader_searches_only_the_projects_they_may_read(db_session: AsyncSession, running: World) -> None:
    """The statement and the language lookup start from the reader's projects; another project's never enter."""
    w = running
    svc = SearchService()
    seen: dict[str, list[int] | None] = {}
    for who in ("reader", "scoped", "outsider", "admin"):
        user = w.user(who)
        params = await svc._visibility_params(db_session, user)
        seen[who] = await svc._keyword_scope(db_session, svc._visibility_cte_sql(user), params, None, None)
    assert seen["admin"] is None
    assert w.project.id in (seen["reader"] or [])
    assert {w.other.id, w.hidden.id}.isdisjoint(seen["reader"] or [])
    assert {w.project.id, w.other.id} <= set(seen["scoped"] or [])
    assert w.hidden.id not in (seen["scoped"] or [])
    assert w.hidden.id not in (seen["outsider"] or [])
    # Within a project scope: the scope itself, if readable, else nothing.
    user = w.user("reader")
    params = await svc._visibility_params(db_session, user)
    cte = svc._visibility_cte_sql(user)
    assert await svc._keyword_scope(db_session, cte, params, w.project.id, None) == [w.project.id]
    assert await svc._keyword_scope(db_session, cte, params, w.hidden.id, None) == []
    results, total, counts = await _search(db_session, w, "reader", "running", project_id=w.hidden.id)
    assert (results, total, counts["all"]) == ([], 0, 0)


async def test_a_statement_past_its_time_limit_is_a_search_timeout(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await db_session.scalar(text("SHOW statement_timeout"))
    monkeypatch.setattr(search_keyword, "SEARCH_STATEMENT_TIMEOUT_MS", 50)
    with pytest.raises(search_keyword.SearchTimeoutError):
        await search_keyword.run_bounded(db_session, "SELECT pg_sleep(1)", {})
    # The savepoint took the cancelled statement and the limit with it.
    assert await db_session.scalar(text("SELECT 1")) == 1
    assert await db_session.scalar(text("SHOW statement_timeout")) == before
    # A lower limit already in force (an anonymous reader's) is kept.
    monkeypatch.setattr(search_keyword, "SEARCH_STATEMENT_TIMEOUT_MS", 60_000)
    outer = await db_session.begin_nested()
    await db_session.execute(text("SET LOCAL statement_timeout = 50"))
    with pytest.raises(search_keyword.SearchTimeoutError):
        await search_keyword.run_bounded(db_session, "SELECT pg_sleep(1)", {})
    await outer.rollback()
    rows = await search_keyword.run_bounded(db_session, "SELECT 2 AS n", {})
    assert [row.n for row in rows] == [2]


async def test_rest_answers_a_search_timeout_with_503(
    client: AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _too_slow(*_args: Any, **_kwargs: Any) -> Any:
        raise search_keyword.SearchTimeoutError

    monkeypatch.setattr(search_keyword, "run_bounded", _too_slow)
    resp = await call(client, world, "reader", "GET", "/api/v1/search/", params={"q": "anything", "mode": "keyword"})
    assert resp.status_code == 503, resp.text
    assert "search_timeout" in resp.text


# ---------------------------------------------------------------------------
# Capped counts
# ---------------------------------------------------------------------------

_MANY = SEARCH_COUNT_CAP + 5


async def _clone_issues(db: AsyncSession, template_id: int, count: int, subject: str) -> None:
    """*count* copies of an issue in its project, numbered from 1000, each titled *subject* and a number."""
    columns = (
        await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = 'issues' AND is_generated = 'NEVER'"
                " AND column_name NOT IN ('id', 'sequence_number', 'subject', 'search_vector')"
                " ORDER BY ordinal_position"
            )
        )
    ).scalars()
    names = ", ".join(columns)
    await db.execute(
        text(
            f"INSERT INTO issues ({names}, sequence_number, subject)"
            f" SELECT {names}, 1000 + g, :subject || ' ' || g FROM issues, generate_series(1, :count) g"
            " WHERE id = :id"
        ),
        {"subject": subject, "count": count, "id": template_id},
    )


@pytest.fixture
async def crowded(db_session: AsyncSession, world: World) -> World:
    await _clone_issues(db_session, world.issues["open"].id, _MANY, "Zebra crossing")
    await _issue(db_session, world.project, 20, world.user("manager"), _ids(world), subject="Zebra quokka sighting")
    await db_session.commit()
    return world


async def test_counts_stop_at_the_cap(db_session: AsyncSession, crowded: World) -> None:
    w = crowded
    results, total, counts = await _search(db_session, w, "admin", "zebra")
    assert len(results) == 25
    assert (total, counts["issues"], counts["all"]) == (
        SEARCH_COUNT_CAP + 1,
        SEARCH_COUNT_CAP + 1,
        SEARCH_COUNT_CAP + 1,
    )
    _results, total, counts = await _search(db_session, w, "reader", "zebra", scope="issues", project_id=w.project.id)
    assert (total, counts["issues"]) == (SEARCH_COUNT_CAP + 1, SEARCH_COUNT_CAP + 1)
    # A rare word is counted exactly, and the deepest page is still served.
    rare, total, counts = await _search(db_session, w, "admin", "zebra quokka")
    assert ([r.title for r in rare], total, counts["issues"]) == ([f"{w.project.key}-20"], 1, 1)
    deep, _total, _counts = await _search(db_session, w, "admin", "zebra", scope="issues", offset=1000, limit=5)
    assert len(deep) == 5


async def test_rest_mcp_and_web_say_1000_plus(
    client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession, crowded: World
) -> None:
    w = crowded
    resp = await call(client, w, "admin", "GET", "/api/v1/search/", params={"q": "zebra", "mode": "keyword"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["total_count"], body["total_is_lower_bound"]) == (SEARCH_COUNT_CAP, True)
    resp = await call(client, w, "admin", "GET", "/api/v1/search/", params={"q": "quokka", "mode": "keyword"})
    assert (resp.json()["total_count"], resp.json()["total_is_lower_bound"]) == (1, False)

    text_out = await mcp_search(db_session, w.user("admin"), "zebra", mode="keyword")
    assert f"({SEARCH_COUNT_CAP}+ total)" in text_out
    text_out = await mcp_search(db_session, w.user("admin"), "quokka", mode="keyword")
    assert "(1 total)" in text_out

    page = await admin_client.get(
        "/search/",
        params={"q": "zebra", "mode": "keyword"},
        cookies={"access_token": admin_client.state.token},  # type: ignore[attr-defined]
    )
    assert page.status_code == 200, page.text
    assert f"{SEARCH_COUNT_CAP}+ results for" in page.text
    assert f"Issues ({SEARCH_COUNT_CAP}+)" in " ".join(page.text.split())
    assert f"of {SEARCH_COUNT_CAP}+" in page.text


async def test_listings_without_a_query_show_exact_counts(
    client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession, crowded: World
) -> None:
    """Filter and tag listings count exactly: more than 1000 matches read as the number, never ``1000+``."""
    w = crowded
    await db_session.execute(
        text("UPDATE issues SET issue_metadata = '{\"zone\": \"north\"}' WHERE subject LIKE 'Zebra crossing %'")
    )
    tag = Tag(project_id=w.project.id, name="Stripes")
    db_session.add(tag)
    await db_session.flush()
    await db_session.execute(
        text(
            "INSERT INTO tag_links (tag_id, issue_id) SELECT :tag, id FROM issues WHERE subject LIKE 'Zebra crossing %'"
        ),
        {"tag": tag.id},
    )
    await db_session.commit()

    cookies = {"access_token": admin_client.state.token}  # type: ignore[attr-defined]
    for params in ({"mf": "zone", "mv": "north"}, {"tag": "Stripes"}):
        page = await admin_client.get("/search/", params=params, cookies=cookies)
        assert page.status_code == 200, page.text
        flat = " ".join(page.text.split())
        assert f"of {_MANY}" in flat, params
        assert f"{SEARCH_COUNT_CAP}+" not in flat, params

    resp = await call(client, w, "admin", "GET", "/api/v1/search/", params={"tag": "Stripes", "mode": "keyword"})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["total_count"], resp.json()["total_is_lower_bound"]) == (_MANY, False)


# ---------------------------------------------------------------------------
# Current wiki versions
# ---------------------------------------------------------------------------


async def _versions(db: AsyncSession, page_id: int) -> list[tuple[int, bool]]:
    rows = await db.execute(
        select(WikiContent.version, WikiContent.is_current)
        .where(WikiContent.page_id == page_id)
        .order_by(WikiContent.version)
        .execution_options(populate_existing=True)
    )
    return [(row.version, row.is_current) for row in rows]


async def _wiki_hits(db: AsyncSession, w: World, query: str) -> tuple[set[str], int]:
    results, _total, counts = await _search(db, w, "admin", query, scope="wiki")
    return _hits(results, "wiki"), counts["wiki"]


async def test_wiki_search_reads_the_current_version_only(db_session: AsyncSession, world: World) -> None:
    w = world
    manager = w.user("manager")
    page = await _page(db_session, w.project, "Release checklist", "Bring the tangerine crates.", manager)
    page, _v2 = await _wiki.update_page(
        db_session, page.id, "Bring the pomegranate crates.", manager, page.lock_version
    )
    await db_session.flush()
    assert await _versions(db_session, page.id) == [(1, False), (2, True)]
    assert await _wiki_hits(db_session, w, "tangerine") == (set(), 0)
    assert await _wiki_hits(db_session, w, "pomegranate") == ({"release-checklist"}, 1)
    # Every version holds the title: one hit, not one per version.
    assert await _wiki_hits(db_session, w, "checklist") == ({"release-checklist"}, 1)

    # Restoring version 1 writes it again as version 3.
    old = await _wiki.get_page_version(db_session, page.id, 1)
    page, _v3 = await _wiki.update_page(db_session, page.id, old.text, manager, page.lock_version)
    await db_session.flush()
    assert await _versions(db_session, page.id) == [(1, False), (2, False), (3, True)]
    assert await _wiki_hits(db_session, w, "tangerine") == ({"release-checklist"}, 1)
    assert await _wiki_hits(db_session, w, "pomegranate") == (set(), 0)
    # History and version reads still see every version.
    history = await _wiki.get_page_history(db_session, page.id)
    assert [v.version for v in history] == [3, 2, 1]
    assert (await _wiki.get_page_version(db_session, page.id, 2)).text == "Bring the pomegranate crates."


async def test_current_version_follows_every_write(db_session: AsyncSession, world: World) -> None:
    """Versions written out of order (an import), a deleted current version and a renumbered one."""
    w = world
    manager = w.user("manager")
    page = await _page(db_session, w.project, "Imported page", "First text.", manager)
    for version in (5, 3):
        db_session.add(WikiContent(page_id=page.id, author_id=manager.id, text=f"Text {version}.", version=version))
        await db_session.flush()
    assert await _versions(db_session, page.id) == [(1, False), (3, False), (5, True)]

    await db_session.execute(text("DELETE FROM wiki_contents WHERE page_id = :p AND version = 5"), {"p": page.id})
    assert await _versions(db_session, page.id) == [(1, False), (3, True)]
    await db_session.execute(
        text("UPDATE wiki_contents SET version = 9 WHERE page_id = :p AND version = 1"), {"p": page.id}
    )
    assert await _versions(db_session, page.id) == [(3, False), (9, True)]
    # A version an INSERT ... ON CONFLICT DO NOTHING skips leaves the current one marked.
    await db_session.execute(
        text(
            "INSERT INTO wiki_contents (page_id, author_id, text, version) VALUES (:p, :a, 'Again.', 9)"
            " ON CONFLICT (page_id, version) DO NOTHING"
        ),
        {"p": page.id, "a": manager.id},
    )
    assert await _versions(db_session, page.id) == [(3, False), (9, True)]
    # The trash and the purge leave nothing current behind.
    await db_session.execute(text("DELETE FROM wiki_pages WHERE id = :p"), {"p": page.id})
    assert await _versions(db_session, page.id) == []


# ---------------------------------------------------------------------------
# Comment chunks carry their project
# ---------------------------------------------------------------------------


async def _chunk_scope(db: AsyncSession, source_type: str, entity_id: int) -> set[tuple[int, str]]:
    rows = await db.execute(
        select(SearchChunk.project_id, SearchChunk.source_type)
        .join(SearchSource, SearchSource.id == SearchChunk.source_id)
        .where(SearchSource.source_type == source_type, SearchSource.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )
    return {(row.project_id, row.source_type) for row in rows}


async def test_comment_chunks_carry_their_project_and_follow_a_move(db_session: AsyncSession, world: World) -> None:
    w = world
    issue = await _issue(db_session, w.project, 30, w.user("manager"), _ids(w), subject="Backup rotation")
    note = Journal(
        issue_id=issue.id,
        project_id=w.project.id,
        user_id=w.user("manager").id,
        notes="The kiwifruit vault is full again",
        sequence=1,
    )
    db_session.add(note)
    await db_session.flush()
    assert await _chunk_scope(db_session, "journal", note.id) == {(w.project.id, "journal")}
    found, _total, counts = await _search(
        db_session, w, "admin", "kiwifruit", scope="comments", project_id=w.project.id
    )
    assert ([r.id for r in found], counts["comments"]) == ([note.id], 1)

    # The issue moves to <P>B: its comment's chunks go with it (and are indexed in 'simple').
    issue.project_id, issue.project_key, issue.sequence_number = w.other.id, w.other.key, 30
    await db_session.flush()
    assert await _chunk_scope(db_session, "journal", note.id) == {(w.other.id, "journal")}
    moved, _total, _counts = await _search(db_session, w, "admin", "kiwifruit", scope="comments", project_id=w.other.id)
    assert [r.id for r in moved] == [note.id]
    left, total, _counts = await _search(db_session, w, "admin", "kiwifruit", scope="comments", project_id=w.project.id)
    assert (left, total) == ([], 0)
    # The private note of the world's open issue stays out for a member.
    private, _total, counts = await _search(db_session, w, "reader", "vendor confidential", scope="comments")
    assert (private, counts["comments"]) == ([], 0)


async def _rest_comment_ids(client: AsyncClient, w: World, who: str, query: str) -> list[int]:
    params = {"q": query, "mode": "keyword", "scope": "comments"}
    resp = await call(client, w, who, "GET", "/api/v1/search/", params=params)
    assert resp.status_code == 200, resp.text
    return [item["id"] for item in resp.json()["items"]]


async def test_a_project_limited_key_follows_a_moved_comment(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A key limited to the old project loses the comments of a moved issue; one for the new project finds them."""
    w = world
    scoped = w.user("scoped")
    # ``scoped`` reads <P> and <P>B; its world key is limited to <P>B. A second key is limited to <P>.
    _key, raw = await ApiKeyService().create_key(
        db_session, scoped.id, "sks-scoped-p", scopes={"projects": [w.project.id]}, check_scope_access=False
    )
    w.keys["scoped_p"] = raw
    issue = await _issue(db_session, w.other, 40, scoped, _ids(w), subject="Greenhouse heating")
    note = Journal(
        issue_id=issue.id, project_id=w.other.id, user_id=scoped.id, notes="The papaya beds need more heat", sequence=1
    )
    db_session.add(note)
    await db_session.commit()
    assert await _rest_comment_ids(client, w, "scoped", "papaya") == [note.id]
    assert await _rest_comment_ids(client, w, "scoped_p", "papaya") == []

    await IssueService().move(db_session, issue, w.project, w.user("admin"))
    await db_session.commit()
    assert await _chunk_scope(db_session, "journal", note.id) == {(w.project.id, "journal")}
    assert await _rest_comment_ids(client, w, "scoped", "papaya") == []
    assert await _rest_comment_ids(client, w, "scoped_p", "papaya") == [note.id]

    # Even a chunk whose project copy lagged behind cannot carry the comment back into <P>B's scope.
    await db_session.execute(
        text(
            "UPDATE search_chunks SET project_id = :stale WHERE source_id IN"
            " (SELECT id FROM search_sources WHERE source_type = 'journal' AND entity_id = :note)"
        ),
        {"stale": w.other.id, "note": note.id},
    )
    await db_session.commit()
    assert await _rest_comment_ids(client, w, "scoped", "papaya") == []
    found, _total, _counts = await _search(db_session, w, "admin", "papaya", scope="comments", project_id=w.other.id)
    assert found == []


@pytest.mark.parametrize("role", ["scoped", "agent_for_reader", "admin"])
async def test_project_walk_matches_global_candidate_order(db_session, running, monkeypatch, role):
    w = running
    params = {"project_ids": [w.project.id, w.other.id, w.other.id], "limit": 2}
    expected = await _search(db_session, w, role, "running", **params)
    original = SearchService._fts_query

    def without_project_walk(self, *args, **kwargs):
        query = original(self, *args, **kwargs)
        query.walk_projects = False
        return query

    monkeypatch.setattr(SearchService, "_fts_query", without_project_walk)
    assert await _search(db_session, w, role, "running", **params) == expected
