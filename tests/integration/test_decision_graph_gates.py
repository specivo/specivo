"""Decisions in the link graph and in search: module gates, administrators, keys, trashed pages, caps, visitors.

The two surfaces read decisions by the same rule (``decision_access``: view
issues with issue tracking on, or read the wiki with the wiki on), so every
check here asks both, or asks the graph in the shape search cannot (depth 2,
the project graph, a capped read). An administrator reads decisions through
the module gates alone, within their key's project limit
(``entity_link_decisions.ReadableProjects``): no project list.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_decisions import DECISION_KINDS
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import EntityLinkService, resolve_root
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.search_service import SearchService
from tests.factories.user import ServiceAccountFactory
from tests.integration.decision_world import World, build_world, call, record

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_service = EntityLinkService()
QUERY = "token expiry"
TITLE = "Shorten the token expiry"
LINKS = "/api/v1/links/"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "DGG")


def _one(w: World) -> str:
    return f"decision:{w.prefix}/1"


async def _link(client: AsyncClient, w: World, who: str, project: Project, number: int, kind: str, target: str) -> None:
    path = f"/api/v1/projects/{project.key}/decisions/{number}/links/"
    resp = await call(client, w, who, "POST", path, json={"link_type": kind, "target": target})
    assert resp.status_code == 201, resp.text


@pytest.fixture
async def decided(client: AsyncClient, world: World) -> World:
    """Decision 1 of ``<P>``: decided on ``open``, implemented by it, documented in the page."""
    w = world
    await record(client, w, title=TITLE, statement="Access tokens expire after one hour.", source=w.ref("open"))
    await _link(client, w, "recorder", w.project, 1, "implemented_by", w.ref("open"))
    await _link(client, w, "recorder", w.project, 1, "documented_in", w.page_ref)
    return w


async def _links(db: AsyncSession, user: User, ref: str, **kwargs: Any) -> LinkGraph:
    root = await resolve_root(db, user, ref)
    return await _service.get_links(db, user, root, **kwargs)


def _edges(graph: LinkGraph) -> set[tuple[str, str, str, str | None]]:
    return {(e.source, e.kind, e.target, e.label) for e in graph.edges}


async def _decision_hits(db: AsyncSession, user: User, query: str = QUERY) -> tuple[list[str], int]:
    results, _total, counts = await SearchService().search(db, query, user=user)
    return [r.title for r in results if r.result_type == "decision"], counts["decisions"]


async def _graph_sees(db: AsyncSession, user: User, w: World) -> bool:
    """Whether *user* finds decision 1 as a graph root (a hidden one is not found)."""
    try:
        graph = await _links(db, user, _one(w), kinds=DECISION_KINDS)
    except NotFoundError, AnonymousAccessDeniedError:
        return False
    assert graph.root is not None
    return graph.root.ref == _one(w)


async def _switch_off(db: AsyncSession, project: Project, module: str) -> None:
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == module))
    await db.flush()
    clear_role_cache(db)


# -- module gates: graph and search agree ----------------------------------------------


@pytest.mark.parametrize(
    ("module", "loses", "keeps"),
    [("wiki", "wiki_reader", "reader"), ("issue_tracking", "reader", "wiki_reader")],
)
async def test_a_module_off_hides_decisions_on_the_graph_and_in_search_alike(
    db_session: AsyncSession, decided: World, module: str, loses: str, keeps: str
) -> None:
    db, w = db_session, decided
    for who in (loses, keeps):
        assert await _graph_sees(db, w.user(who), w), who
        assert await _decision_hits(db, w.user(who)) == ([_one(w)], 1), who

    await _switch_off(db, w.project, module)

    assert await _graph_sees(db, w.user(loses), w) is False
    assert await _decision_hits(db, w.user(loses)) == ([], 0)
    assert await _graph_sees(db, w.user(keeps), w)
    assert await _decision_hits(db, w.user(keeps)) == ([_one(w)], 1)


async def test_an_administrator_loses_decisions_only_with_both_modules_off(
    db_session: AsyncSession, decided: World
) -> None:
    """The module gates hold for administrators too, on both surfaces; one module on is enough."""
    db, w = db_session, decided
    admin = w.user("admin")
    await _switch_off(db, w.project, "wiki")
    assert await _graph_sees(db, admin, w)
    assert await _decision_hits(db, admin) == ([_one(w)], 1)
    # The page is gone with the wiki: only the issue ends are left.
    graph = await _links(db, admin, _one(w), kinds=DECISION_KINDS)
    assert {e.target for e in graph.edges} == {w.ref("open")}
    # The gate is in the SQL: the page's link takes no place under the cap.
    capped = await _links(db, admin, _one(w), kinds=["decision_link"], limit=1)
    assert _edges(capped) == {(_one(w), "decision_link", w.ref("open"), "implemented_by")}
    assert capped.truncated is False

    await _switch_off(db, w.project, "issue_tracking")
    assert await _graph_sees(db, admin, w) is False
    assert await _decision_hits(db, admin) == ([], 0)


# -- an administrator behind a project-limited key -----------------------------------------


@pytest.fixture
async def spread(client: AsyncClient, decided: World) -> World:
    """Also decision 1 of ``<P>B`` (implemented by its issue, related to ``open`` in ``<P>``) and of ``<P>H``.

    And ``<P>``'s decision 1 relates to ``<P>B-1``: a decision outside a key limited to ``<P>B``, on an issue inside.
    """
    w = decided
    for project, issue in ((w.other, "other"), (w.hidden, "hidden")):
        resp = await call(
            client,
            w,
            "admin",
            "POST",
            f"/api/v1/projects/{project.key}/decisions/",
            json={"title": f"{TITLE} in {project.key}", "statement": "Tokens expire after one hour there too."},
        )
        assert resp.status_code == 201, resp.text
        await _link(client, w, "admin", project, 1, "implemented_by", w.ref(issue))
    await _link(client, w, "admin", w.other, 1, "relates", w.ref("open"))
    await _link(client, w, "admin", w.project, 1, "relates", w.ref("other"))
    return w


async def _limited_admin_key(db: AsyncSession, w: World) -> str:
    _key, raw = await ApiKeyService().create_key(
        db, w.user("admin").id, "dgg-admin-limited", scopes={"projects": [w.other.id]}, check_scope_access=False
    )
    await db.commit()
    return raw


async def test_an_administrator_without_a_key_limit_reads_every_projects_decisions(
    db_session: AsyncSession, spread: World
) -> None:
    db, w = db_session, spread
    admin = w.user("admin")
    hits, count = await _decision_hits(db, admin)
    assert sorted(hits) == sorted([_one(w), f"decision:{w.prefix}B/1", f"decision:{w.prefix}H/1"])
    assert count == 3
    other = f"decision:{w.prefix}B/1"
    graph = await _links(db, admin, other, kinds=["decision_link"])
    assert _edges(graph) == {
        (other, "decision_link", w.ref("other"), "implemented_by"),
        (other, "decision_link", w.ref("open"), "relates"),
    }


async def test_an_administrator_behind_a_limited_key_reads_only_its_projects(
    client: AsyncClient, db_session: AsyncSession, spread: World
) -> None:
    db, w = db_session, spread
    key = await _limited_admin_key(db, w)
    headers = {"Authorization": f"Bearer {key}"}
    other = f"decision:{w.prefix}B/1"

    # Graph: the decision of the key's project, without its edge into a project outside the limit.
    resp = await client.get(LINKS, params={"ref": other, "kinds": "decision_link"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert [(e["target"], e["label"]) for e in resp.json()["edges"]] == [(w.ref("other"), "implemented_by")]
    assert w.ref("open") not in resp.text
    # The key limit is in the SQL: the link into ``<P>`` takes no place under the cap.
    resp = await client.get(LINKS, params={"ref": other, "kinds": "decision_link", "limit": 1}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert [(e["target"], e["label"]) for e in resp.json()["edges"]] == [(w.ref("other"), "implemented_by")]
    assert resp.json()["truncated"] is False
    for outside in (_one(w), f"decision:{w.prefix}H/1", w.ref("open")):
        resp = await client.get(LINKS, params={"ref": outside}, headers=headers)
        assert resp.status_code == 404, (outside, resp.text)
    # The project graph of the key's project shows the decision with its issue, and nothing of the others.
    project_graph = f"/api/v1/projects/{w.other.key}/links/"
    resp = await client.get(project_graph, params={"kinds": "decision_link"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert {(e["source"], e["target"]) for e in resp.json()["edges"]} == {(other, w.ref("other"))}

    # Search: only the key's project's decision, in the hits and in the counts.
    resp = await client.get(
        "/api/v1/search/", params={"q": QUERY, "scope": "decisions", "mode": "keyword"}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    assert [i["title"] for i in resp.json()["items"]] == [other]
    assert resp.json()["total_count"] == 1


async def test_a_path_of_a_limited_administrator_stops_at_the_key_limit(
    db_session: AsyncSession, spread: World
) -> None:
    """``<P>B-1`` reaches ``open`` through a decision; behind a key limited to ``<P>B`` it does not."""
    db, w = db_session, spread
    admin = w.user("admin")
    start = await resolve_root(db, admin, w.ref("other"))
    goal = await resolve_root(db, admin, w.ref("open"))
    free = (await find_path(db, admin, start, goal, types=["decision_link"])).as_dict()
    # Through either project's decision: both link the two issues.
    refs = [n["ref"] for n in free["path"]["nodes"]]
    assert (refs[0], refs[-1], len(refs)) == (w.ref("other"), w.ref("open"), 3)
    assert refs[1] in (f"decision:{w.prefix}B/1", _one(w))
    with bound_scope(ProjectScope(frozenset({w.other.id}))):
        limited = (await find_path(db, admin, start, goal, types=["decision_link"])).as_dict()
    assert limited["path"] is None


async def test_a_key_limited_to_nothing_reads_no_decision(db_session: AsyncSession, spread: World) -> None:
    db, w = db_session, spread
    admin = w.user("admin")
    root = await resolve_root(db, admin, w.ref("open"))
    with bound_scope(ProjectScope(frozenset())):
        graph = await _service.get_links(db, admin, root, kinds=DECISION_KINDS, limit=1)
    assert graph.edges == []
    # Nothing was read at all: an unfiltered read would have hit the cap.
    assert graph.truncated is False


async def test_a_limited_administrator_reads_its_projects_decisions_through_the_cap(
    db_session: AsyncSession, spread: World
) -> None:
    """Behind a key limited to ``<P>B``, the link into ``<P>`` neither shows nor fills the cap."""
    db, w = db_session, spread
    admin = w.user("admin")
    other = f"decision:{w.prefix}B/1"
    root = await resolve_root(db, admin, other)
    with bound_scope(ProjectScope(frozenset({w.other.id}))):
        graph = await _service.get_links(db, admin, root, kinds=["decision_link"], limit=1)
    assert _edges(graph) == {(other, "decision_link", w.ref("other"), "implemented_by")}
    assert graph.truncated is False
    # From the issue inside the limit: ``<P>``'s decision on it is outside, so it takes no place under the cap.
    issue = await resolve_root(db, admin, w.ref("other"))
    with bound_scope(ProjectScope(frozenset({w.other.id}))):
        from_issue = await _service.get_links(db, admin, issue, kinds=["decision_link"], limit=1)
    assert _edges(from_issue) == {(other, "decision_link", w.ref("other"), "implemented_by")}
    assert from_issue.truncated is False
    unlimited = await _service.get_links(db, admin, issue, kinds=["decision_link"], limit=1)
    assert unlimited.truncated is True


async def test_an_administrator_agent_for_a_non_administrator_has_no_admin_reads(
    client: AsyncClient, db_session: AsyncSession, spread: World
) -> None:
    """Its admin rights are held back: it reads with its own roles (none here), on the graph and in search."""
    db, w = db_session, spread
    service = ApiKeyService()
    keys: dict[str, str] = {}
    for name, works_for in (("held", w.user("reader").id), ("free", None)):
        agent = ServiceAccountFactory.build(
            login=f"dgg_admin_agent_{name}",
            display_name=f"DGG admin agent {name}",
            status="active",
            is_admin=True,
            works_for_id=works_for,
        )
        db.add(agent)
        await db.flush()
        _key, keys[name] = await service.create_key(db, agent.id, f"dgg-admin-agent-{name}", check_scope_access=False)
    await db.commit()
    hidden = f"decision:{w.prefix}H/1"
    params = {"q": QUERY, "scope": "decisions", "mode": "keyword"}
    for name, sees in (("free", True), ("held", False)):
        headers = {"Authorization": f"Bearer {keys[name]}"}
        resp = await client.get(LINKS, params={"ref": hidden, "kinds": "decision_link"}, headers=headers)
        assert resp.status_code == (200 if sees else 404), (name, resp.text)
        resp = await client.get("/api/v1/search/", params=params, headers=headers)
        assert resp.status_code == 200, (name, resp.text)
        assert (hidden in [i["title"] for i in resp.json()["items"]]) is sees, name


# -- trashed pages and a wiki switched off -----------------------------------------------------


@pytest.mark.parametrize("who", ["recorder", "admin"])
async def test_a_link_to_a_trashed_page_is_left_out(db_session: AsyncSession, decided: World, who: str) -> None:
    db, w = db_session, decided
    user = w.user(who)
    assert (_one(w), "decision_link", w.page_ref, "documented_in") in _edges(
        await _links(db, user, _one(w), kinds=["decision_link"])
    )
    assert w.page is not None
    w.page.deleted_at = datetime.now(UTC)
    await db.flush()
    # Under a cap of one: the trashed page's link takes no place under it.
    graph = await _links(db, user, _one(w), kinds=["decision_link"], limit=1)
    assert _edges(graph) == {(_one(w), "decision_link", w.ref("open"), "implemented_by")}
    assert w.page_ref not in {n.ref for n in graph.nodes}
    assert graph.truncated is False


@pytest.mark.parametrize("who", ["recorder", "admin"])
async def test_a_link_to_a_page_of_a_wiki_switched_off_is_left_out(
    db_session: AsyncSession, decided: World, who: str
) -> None:
    db, w = db_session, decided
    user = w.user(who)
    await _switch_off(db, w.project, "wiki")
    graph = await _links(db, user, _one(w), kinds=["decision_link"])
    assert _edges(graph) == {(_one(w), "decision_link", w.ref("open"), "implemented_by")}
    assert w.page_ref not in {n.ref for n in graph.nodes}
    # From the issue too: its decision is still readable (issue tracking is on).
    from_issue = await _links(db, user, w.ref("open"), kinds=["decision_link"])
    assert _edges(from_issue) == {(_one(w), "decision_link", w.ref("open"), "implemented_by")}


# -- depth 2, the project graph, a capped read -------------------------------------------------


@pytest.mark.parametrize("who", ["recorder", "admin"])
async def test_a_link_met_from_both_ends_at_depth_two_is_listed_once(
    db_session: AsyncSession, decided: World, who: str
) -> None:
    db, w = db_session, decided
    graph = await _links(db, w.user(who), w.ref("open"), depth=2, kinds=DECISION_KINDS)
    ids = [e.id for e in graph.edges]
    assert len(ids) == len(set(ids)), ids
    implemented = [e for e in graph.edges if e.label == "implemented_by"]
    assert len(implemented) == 1
    # The second hop reached the page from the decision.
    assert (_one(w), "decision_link", w.page_ref, "documented_in") in _edges(graph)


@pytest.mark.parametrize("who", ["recorder", "admin"])
async def test_the_project_graph_shows_decision_edges(db_session: AsyncSession, decided: World, who: str) -> None:
    db, w = db_session, decided
    graph = await _service.get_project_graph(db, w.user(who), w.project.id, kinds=DECISION_KINDS)
    assert graph.root is None
    assert {
        (_one(w), "decision_link", w.ref("open"), "implemented_by"),
        (_one(w), "decision_link", w.page_ref, "documented_in"),
        (_one(w), "decided_in", w.ref("open"), None),
    } <= _edges(graph)
    (decision,) = [n for n in graph.nodes if n.type == "decision"]
    assert (decision.ref, decision.status) == (_one(w), "accepted")


@pytest.mark.parametrize("who", ["recorder", "admin"])
async def test_a_capped_decision_read_is_truncated(db_session: AsyncSession, decided: World, who: str) -> None:
    db, w = db_session, decided
    graph = await _links(db, w.user(who), _one(w), kinds=["decision_link"], limit=1)
    assert len(graph.edges) == 1
    assert graph.truncated is True
    whole = await _links(db, w.user(who), _one(w), kinds=["decision_link"])
    assert len(whole.edges) == 2
    assert whole.truncated is False


# -- anonymous visitors --------------------------------------------------------------------------


async def _open_to_visitors(db: AsyncSession, w: World, permissions: list[Permission]) -> User:
    admin = w.user("admin")
    w.project.is_public = True
    await db.flush()
    await set_anonymous_permissions(db, w.project, permissions, admin)
    await set_anonymous_access_enabled(db, True, admin, confirmed_projects=[w.project.key])
    clear_role_cache(db)
    visitor = await get_anonymous_user(db)
    assert visitor is not None
    return visitor


async def test_a_visitor_reads_decisions_of_a_public_project_on_the_graph_and_in_search(
    db_session: AsyncSession, spread: World
) -> None:
    db, w = db_session, spread
    visitor = await _open_to_visitors(db, w, [Permission.VIEW_ISSUES])
    assert await _decision_hits(db, visitor) == ([_one(w)], 1)
    graph = await _links(db, visitor, w.ref("open"), kinds=["decision_link"])
    # The decision of ``<P>B`` relates to ``open`` too, but its project is not public.
    assert _edges(graph) == {(_one(w), "decision_link", w.ref("open"), "implemented_by")}
    # Issues only: the page and its link stay hidden.
    assert w.page_ref not in {n.ref for n in (await _links(db, visitor, _one(w), kinds=DECISION_KINDS)).nodes}


async def test_a_visitor_without_a_read_permission_gets_no_decision(db_session: AsyncSession, decided: World) -> None:
    db, w = db_session, decided
    visitor = await _open_to_visitors(db, w, [Permission.VIEW_WIKI])
    await _switch_off(db, w.project, "wiki")
    assert await _decision_hits(db, visitor) == ([], 0)
    assert await _graph_sees(db, visitor, w) is False
