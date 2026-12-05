"""Decisions in the link graph: a decision as a root, its edges from an issue or page, paths and visibility.

Driven as non-admin members with different roles (an admin bypasses the
roles): ``recorder`` (issues, wiki, decisions), ``reader`` (issues only),
``wiki_reader`` (wiki only), ``manager`` (``*``), ``outsider`` (no
membership) and ``scoped`` (a key limited to another project). A decision, a
source or a target the reader may not see is absent along with its edge.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision, DecisionLink
from specivo.services.entity_link_compact import compact_graph
from specivo.services.entity_link_decisions import DECISION_KINDS
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import EntityLinkService, resolve_root
from tests.integration.decision_world import World, build_world, call, record

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_service = EntityLinkService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "DGR")


def _url(world: World, number: int, tail: str = "") -> str:
    return f"{world.base}{number}/{tail}"


async def _link(client: AsyncClient, world: World, number: int, link_type: str, target: str) -> dict[str, Any]:
    body = {"link_type": link_type, "target": target}
    resp = await call(client, world, "recorder", "POST", _url(world, number, "links/"), json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _decision_id(db: AsyncSession, world: World, number: int) -> int:
    found = await db.scalar(
        select(Decision.id).where(Decision.project_id == world.project.id, Decision.number == number)
    )
    assert found is not None
    return int(found)


async def _links(db: AsyncSession, world: World, who: str, ref: str, **kwargs: Any) -> LinkGraph:
    user = world.user(who)
    root = await resolve_root(db, user, ref)
    return await _service.get_links(db, user, root, **kwargs)


def _edges(graph: LinkGraph) -> set[tuple[str, str, str, str | None]]:
    return {(e.source, e.kind, e.target, e.label) for e in graph.edges}


@pytest.fixture
async def decided(client: AsyncClient, world: World) -> World:
    """Decision 1 decided on ``open``, implemented by it and documented in the page; decision 2 supersedes it."""
    await record(client, world, title="Shorten the token expiry", source=world.ref("open"))
    await _link(client, world, 1, "implemented_by", world.ref("open"))
    await _link(client, world, 1, "documented_in", world.page_ref)
    await record(client, world, title="Expire tokens after one hour")
    resp = await call(client, world, "recorder", "POST", _url(world, 1, "supersede/"), json={"by": 2})
    assert resp.status_code == 200, resp.text
    return world


async def test_decision_root_shows_items_source_and_supersession(db_session: AsyncSession, decided: World) -> None:
    w = decided
    one, two = f"decision:{w.prefix}/1", f"decision:{w.prefix}/2"
    graph = await _links(db_session, w, "recorder", one, kinds=DECISION_KINDS)
    assert graph.root is not None
    assert graph.root.ref == one
    assert _edges(graph) == {
        (one, "decision_link", w.ref("open"), "implemented_by"),
        (one, "decision_link", w.page_ref, "documented_in"),
        (one, "decided_in", w.ref("open"), None),
        (two, "supersedes", one, None),
    }
    nodes = {n.ref: n for n in [graph.root, *graph.nodes]}
    assert nodes[one].type == "decision"
    assert nodes[one].title == "Shorten the token expiry"
    assert nodes[one].status == "superseded"
    assert nodes[two].status == "accepted"


async def test_each_end_only_when_the_reader_may_see_it(db_session: AsyncSession, decided: World) -> None:
    w = decided
    one = f"decision:{w.prefix}/1"
    # Issues only: the page and its edge are absent.
    reader = _edges(await _links(db_session, w, "reader", one, kinds=DECISION_KINDS))
    assert (one, "decision_link", w.page_ref, "documented_in") not in reader
    assert (one, "decision_link", w.ref("open"), "implemented_by") in reader
    # The wiki only: the decision is readable, the issues and their edges are not.
    wiki = await _links(db_session, w, "wiki_reader", one, kinds=DECISION_KINDS)
    assert {e.target for e in wiki.edges if e.source == one} == {w.page_ref}
    assert w.ref("open") not in {n.ref for n in wiki.nodes}


async def test_an_outsider_and_another_projects_key_get_no_decision(
    client: AsyncClient, db_session: AsyncSession, decided: World
) -> None:
    w = decided
    for who in ("outsider", "scoped"):
        resp = await call(client, w, who, "GET", "/api/v1/links/", params={"ref": f"decision:{w.prefix}/1"})
        assert resp.status_code == 404, (who, resp.text)
        assert "token" not in resp.text.lower()
    ok = await call(client, w, "recorder", "GET", "/api/v1/links/", params={"ref": f"decision:{w.prefix}/1"})
    assert ok.status_code == 200, ok.text
    assert {e["kind"] for e in ok.json()["edges"]} >= {"decision_link", "decided_in", "supersedes"}


async def test_issue_root_lists_the_decision_it_implements(db_session: AsyncSession, decided: World) -> None:
    w = decided
    one = f"decision:{w.prefix}/1"
    graph = await _links(db_session, w, "reader", w.ref("open"), kinds=["decision_link"])
    assert _edges(graph) == {(one, "decision_link", w.ref("open"), "implemented_by")}
    (decision,) = [n for n in graph.nodes if n.type == "decision"]
    assert (decision.ref, decision.status) == (one, "superseded")
    page = await _links(db_session, w, "wiki_reader", w.page_ref, kinds=DECISION_KINDS)
    assert _edges(page) == {(one, "decision_link", w.page_ref, "documented_in")}


async def test_supersedes_points_from_the_newer_decision(db_session: AsyncSession, decided: World) -> None:
    w = decided
    one, two = f"decision:{w.prefix}/1", f"decision:{w.prefix}/2"
    out_of_old = await _links(db_session, w, "recorder", one, direction="out", kinds=["supersedes"])
    assert out_of_old.edges == []
    into_old = await _links(db_session, w, "recorder", one, direction="in", kinds=["supersedes"])
    assert _edges(into_old) == {(two, "supersedes", one, None)}
    out_of_new = await _links(db_session, w, "recorder", two, direction="out", kinds=["supersedes"])
    assert _edges(out_of_new) == {(two, "supersedes", one, None)}


async def test_edges_carry_id_time_and_provenance(db_session: AsyncSession, decided: World) -> None:
    w = decided
    one_id = await _decision_id(db_session, w, 1)
    link_id = await db_session.scalar(
        select(DecisionLink.id).where(DecisionLink.decision_id == one_id, DecisionLink.link_type == "implemented_by")
    )
    graph = await _links(db_session, w, "recorder", f"decision:{w.prefix}/1", kinds=DECISION_KINDS)
    by_kind = {(e.kind, e.label): e for e in graph.edges}
    implemented = by_kind[("decision_link", "implemented_by")]
    assert implemented.id == f"decision_link:{link_id}"
    assert implemented.at is not None
    assert implemented.provenance is not None
    assert implemented.provenance["origin"] == "agent"
    decided_in = by_kind[("decided_in", None)]
    assert decided_in.id == f"decided_in:{one_id}"
    assert decided_in.at is not None
    assert decided_in.provenance is not None
    supersedes = by_kind[("supersedes", None)]
    assert supersedes.id is None
    assert supersedes.provenance is None
    assert supersedes.at is not None


async def test_a_hidden_source_is_left_out_with_its_edge(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await record(client, w, "manager", title="Vendor choice", source=w.ref("secret"))
    await record(client, w, "manager", title="Price note", source=f"{w.ref('open')}#2")
    await record(client, w, "manager", title="Agreed in the thread", source=f"{w.ref('open')}#1")
    one, two, three = (f"decision:{w.prefix}/{n}" for n in (1, 2, 3))
    for who in ("reader", "recorder"):
        assert (await _links(db_session, w, who, one, kinds=["decided_in"])).edges == []
        assert w.ref("secret") not in {n.ref for n in (await _links(db_session, w, who, one)).nodes}
        # A private comment is shown to administrators only, like every comment on the graph.
        assert (await _links(db_session, w, who, two, kinds=["decided_in"])).edges == []
    manager = await _links(db_session, w, "manager", one, kinds=["decided_in"])
    assert _edges(manager) == {(one, "decided_in", w.ref("secret"), None)}
    admin = await _links(db_session, w, "admin", two, kinds=["decided_in"])
    assert [(e.target, e.via) for e in admin.edges] == [(w.ref("open"), f"{w.ref('open')}#2")]
    public = await _links(db_session, w, "reader", three, kinds=["decided_in"])
    assert [(e.target, e.via) for e in public.edges] == [(w.ref("open"), f"{w.ref('open')}#1")]
    # From the issue: the reader sees only the decision whose source they may read.
    from_issue = await _links(db_session, w, "reader", w.ref("open"), kinds=["decided_in"])
    assert {e.source for e in from_issue.edges} == {three}


async def test_a_path_runs_through_a_decision(db_session: AsyncSession, decided: World) -> None:
    w = decided
    user = w.user("recorder")
    start = await resolve_root(db_session, user, w.ref("open"))
    goal = await resolve_root(db_session, user, w.page_ref)
    data = (await find_path(db_session, user, start, goal)).as_dict()
    assert data["reason"] is None
    assert [n["ref"] for n in data["path"]["nodes"]] == [w.ref("open"), f"decision:{w.prefix}/1", w.page_ref]
    typed = (await find_path(db_session, user, start, goal, types=["decision_link"])).as_dict()
    assert typed["path"]["hops"] == 2
    # The reader may not see the page: no path, and nothing of it is named.
    reader = w.user("reader")
    assert (await find_path(db_session, reader, start, goal)).as_dict()["path"] is None


async def test_compact_line_names_the_link_type(db_session: AsyncSession, decided: World) -> None:
    w = decided
    graph = await _links(db_session, w, "recorder", w.ref("open"), kinds=["decision_link"])
    lines = compact_graph(graph).splitlines()
    (line,) = [line for line in lines if "-decision_link:" in line]
    head = f'decision:{w.prefix}/1 "Shorten the token expiry" [superseded] -decision_link:implemented_by->'
    assert line.startswith(head)
    assert w.ref("open") in line


async def test_a_deleted_decision_leaves_the_graph(
    client: AsyncClient, db_session: AsyncSession, decided: World
) -> None:
    w = decided
    assert (await call(client, w, "recorder", "DELETE", _url(w, 1))).status_code == 204
    graph = await _links(db_session, w, "recorder", w.ref("open"), kinds=DECISION_KINDS)
    assert graph.edges == []
    gone = await call(client, w, "recorder", "GET", "/api/v1/links/", params={"ref": f"decision:{w.prefix}/1"})
    assert gone.status_code == 404


async def test_hidden_rows_take_no_place_under_the_cap(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """A link to an issue the reader may not see is read first by id, yet neither fills the cap nor truncates."""
    w = world
    await record(client, w, "manager", title="Vendor terms")
    for link_type, target in (("relates", w.ref("secret")), ("implemented_by", w.ref("open"))):
        body = {"link_type": link_type, "target": target}
        resp = await call(client, w, "manager", "POST", _url(w, 1, "links/"), json=body)
        assert resp.status_code == 201, resp.text
    one = f"decision:{w.prefix}/1"
    graph = await _links(db_session, w, "reader", one, kinds=["decision_link"], limit=1)
    assert _edges(graph) == {(one, "decision_link", w.ref("open"), "implemented_by")}
    assert graph.truncated is False


async def test_decision_edges_cannot_be_reviewed(db_session: AsyncSession, decided: World) -> None:
    """Decision links belong to the decision log: their edge ids are no link the review confirms or rejects."""
    from specivo.core.exceptions import ValidationError
    from specivo.services.link_review import review

    w = decided
    graph = await _links(db_session, w, "manager", f"decision:{w.prefix}/1", kinds=DECISION_KINDS)
    ids = [e.id for e in graph.edges if e.id]
    assert ids
    for edge_id in ids:
        with pytest.raises(ValidationError):
            await review(db_session, w.user("manager"), "confirm", edge_id)


async def test_time_window_on_decision_edges(db_session: AsyncSession, decided: World) -> None:
    """Links and sources keep their time; ``as_of`` leaves supersessions out (they keep no time of their own)."""
    from datetime import UTC, datetime, timedelta

    from specivo.core.time_window import TimeWindow

    w = decided
    one = f"decision:{w.prefix}/1"
    now = datetime.now(UTC)
    later = await _links(db_session, w, "recorder", one, kinds=DECISION_KINDS, window=TimeWindow(as_of=now))
    assert {e.kind for e in later.edges} == {"decision_link", "decided_in"}
    before = TimeWindow(as_of=now - timedelta(days=1))
    assert (await _links(db_session, w, "recorder", one, kinds=DECISION_KINDS, window=before)).edges == []
    since = TimeWindow(since=now + timedelta(minutes=5))
    assert (await _links(db_session, w, "recorder", one, kinds=DECISION_KINDS, window=since)).edges == []


async def test_a_decision_without_a_source_has_no_decided_in_edge(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await record(client, w, title="Keep one region")
    assert (await _links(db_session, w, "recorder", f"decision:{w.prefix}/1", kinds=["decided_in"])).edges == []
