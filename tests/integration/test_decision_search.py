"""Decisions in search: indexed on record, edit and delete; the ``decisions`` scope; status; who sees a hit.

Decisions are recorded over REST, so the real indexing path (the search
index's flush hook) writes their chunks. Visibility is checked with
non-admin members: ``reader`` (issues only) and ``wiki_reader`` (wiki only)
read decisions, ``outsider`` (no membership) and ``scoped`` (a key limited to
another project) get neither a hit nor a count. No embedding model is
involved: keyword search alone finds decisions.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.search_service import SearchService
from tests.integration.decision_world import World, build_world, call, record

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

QUERY = "token expiry"
TITLE = "Shorten the token expiry"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "DSR")


@pytest.fixture
async def decided(client: AsyncClient, world: World) -> World:
    await record(
        client,
        world,
        title=TITLE,
        statement="Access tokens expire after one hour.",
        rationale="Stolen tokens stop working soon.",
    )
    return world


async def _search(db: AsyncSession, world: World, who: str, query: str = QUERY, **kwargs: Any) -> tuple:
    return await SearchService().search(db, query, user=world.user(who), **kwargs)


def _decision_hits(results: list) -> list[tuple[str, str | None, str | None]]:
    return [(r.title, r.subtitle, r.status) for r in results if r.result_type == "decision"]


async def test_keyword_search_finds_a_decision_with_its_status(db_session: AsyncSession, decided: World) -> None:
    w = decided
    for who in ("reader", "wiki_reader", "recorder"):
        results, total, counts = await _search(db_session, w, who)
        assert _decision_hits(results) == [(f"decision:{w.prefix}/1", TITLE, "accepted")], who
        assert counts["decisions"] == 1, who
        assert total >= 1
    # The rationale is indexed too.
    results, _total, _counts = await _search(db_session, w, "reader", "stolen tokens")
    assert _decision_hits(results) == [(f"decision:{w.prefix}/1", TITLE, "accepted")]


async def test_scope_keeps_or_drops_decisions(db_session: AsyncSession, decided: World) -> None:
    w = decided
    issues, issues_total, _ = await _search(db_session, w, "reader", scope="issues")
    assert _decision_hits(issues) == []
    assert all(r.result_type == "issue" for r in issues)
    assert issues_total == len(issues)
    only, only_total, counts = await _search(db_session, w, "reader", scope="decisions")
    assert [(r.result_type, r.title) for r in only] == [("decision", f"decision:{w.prefix}/1")]
    assert only_total == 1
    assert counts["decisions"] == 1


async def test_a_non_member_gets_no_hit_and_no_count(db_session: AsyncSession, decided: World) -> None:
    w = decided
    for scope in ("all", "decisions"):
        results, _total, counts = await _search(db_session, w, "outsider", scope=scope)
        assert _decision_hits(results) == [], scope
        assert counts["decisions"] == 0, scope
        scoped, total, counts = await _search(db_session, w, "outsider", scope=scope, project_id=w.project.id)
        assert (scoped, total, counts["decisions"]) == ([], 0, 0), scope


async def test_rest_scope_and_a_project_limited_key(client: AsyncClient, decided: World) -> None:
    w = decided
    params = {"q": QUERY, "scope": "decisions", "mode": "keyword"}
    resp = await call(client, w, "reader", "GET", "/api/v1/search/", params=params)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [(i["result_type"], i["title"], i["status"]) for i in items] == [
        ("decision", f"decision:{w.prefix}/1", "accepted")
    ]
    for who in ("scoped", "outsider"):
        resp = await call(client, w, who, "GET", "/api/v1/search/", params=params)
        assert resp.status_code == 200, (who, resp.text)
        assert resp.json()["items"] == [], who
        assert resp.json()["total_count"] == 0, who
        assert TITLE not in resp.text
    # Hybrid search finds it without an embedding model.
    resp = await call(client, w, "reader", "GET", "/api/v1/search/", params={"q": QUERY, "mode": "hybrid"})
    assert resp.status_code == 200, resp.text
    assert ("decision", f"decision:{w.prefix}/1") in [(i["result_type"], i["title"]) for i in resp.json()["items"]]


async def test_edit_supersede_and_delete(client: AsyncClient, db_session: AsyncSession, decided: World) -> None:
    w = decided
    one = f"{w.base}1/"
    current = (await call(client, w, "recorder", "GET", one)).json()
    resp = await call(
        client,
        w,
        "recorder",
        "PATCH",
        one,
        json={"lock_version": current["lock_version"], "title": "Rotate the signing keys monthly"},
    )
    assert resp.status_code == 200, resp.text
    renamed, _total, _counts = await _search(db_session, w, "reader", "signing keys")
    assert _decision_hits(renamed) == [(f"decision:{w.prefix}/1", "Rotate the signing keys monthly", "accepted")]

    await record(client, w, title="Use short sessions", statement="Sessions end after one hour.")
    resp = await call(client, w, "recorder", "POST", f"{one}supersede/", json={"by": 2})
    assert resp.status_code == 200, resp.text
    superseded, _total, _counts = await _search(db_session, w, "reader", "signing keys")
    assert _decision_hits(superseded) == [(f"decision:{w.prefix}/1", "Rotate the signing keys monthly", "superseded")]

    assert (await call(client, w, "recorder", "DELETE", one)).status_code == 204
    gone, _total, counts = await _search(db_session, w, "reader", "signing keys")
    assert _decision_hits(gone) == []
    assert counts["decisions"] == 0
