"""REST link graph reads with a time window: ``since``, ``until`` and ``as_of`` on every link route."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from specivo.models.wiki import WikiPage
from tests.factories.user import TEST_PASSWORD
from tests.integration.link_graph_helpers import World, build_world, issue, page, rebuild, wiki_ref

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

EARLY = datetime(2026, 11, 1, 9, tzinfo=UTC)
WINDOWS = (
    "",
    "since=2026-11-01",
    "until=2026-11-30",
    "since=2026-11-09&until=2026-11-11",
    "as_of=2026-11-20",
    "as_of=2026-11-10T12:00:00Z",
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ELW")


@pytest.fixture
async def reader_client(client: AsyncClient, world: World) -> AsyncClient:
    resp = await client.post("/api/v1/auth/login/", json={"login": world.reader.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
    return client


async def _early(db: AsyncSession, *rows: Issue | WikiPage) -> None:
    for row in rows:
        model = type(row)
        await db.execute(update(model).where(model.id == row.id).values(created_at=EARLY))
    await db.commit()


async def _relate(db: AsyncSession, a: Issue, b: Issue, day: int) -> None:
    relation = IssueRelation(issue_from_id=a.id, issue_to_id=b.id, relation_type="relates")
    db.add(relation)
    await db.flush()
    await db.execute(
        update(IssueRelation)
        .where(IssueRelation.id == relation.id)
        .values(created_at=datetime(2026, 11, day, 12, tzinfo=UTC))
    )
    await db.commit()


async def test_every_link_route_takes_the_window_and_dates_each_edge(reader_client, db_session, world):
    db = db_session
    doc = await page(db, world, world.home, "Overview")
    other = await issue(db, world, world.home, "Other")
    root = await issue(db, world, world.home, "Root", "See [[Overview]].")
    await _early(db, doc, other, root)
    await rebuild(db, root)
    written = datetime(2026, 11, 20, tzinfo=UTC)
    await db.execute(update(EntityLink).where(EntityLink.source_issue_id == root.id).values(created_at=written))
    await db.commit()
    await _relate(db, root, other, 10)
    key = world.home.key

    resp = await reader_client.get(f"/api/v1/issues/{root.display_key}/links/?until=2026-11-15")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert [(e["kind"], e["at"]) for e in data["edges"]] == [("relation", "2026-11-10T12:00:00Z")]
    assert data["window"] == {"since": None, "until": "2026-11-16T00:00:00Z", "as_of": None}
    assert data["as_of_semantics"] is None

    plain = (await reader_client.get(f"/api/v1/issues/{root.display_key}/links/")).json()
    assert {e["kind"]: e["at"] for e in plain["edges"]} == {
        "relation": "2026-11-10T12:00:00Z",
        "wiki_link": "2026-11-20T00:00:00Z",
    }
    assert plain["window"] is None

    back = await reader_client.get(f"/api/v1/projects/{key}/wiki/overview/links/?direction=in&since=2026-11-15")
    assert [e["source"] for e in back.json()["edges"]] == [root.display_key]
    none_yet = await reader_client.get(f"/api/v1/projects/{key}/wiki/overview/links/?direction=in&until=2026-11-15")
    assert none_yet.json()["edges"] == []
    assert none_yet.json()["root"]["ref"] == wiki_ref(world.home, "overview")

    generic = await reader_client.get(f"/api/v1/links/?ref={root.display_key}&as_of=2026-11-15")
    body = generic.json()
    assert {e["kind"] for e in body["edges"]} == {"relation"}
    assert body["as_of_semantics"] == "created_before"
    assert body["root"]["status_as_of"] == "2026-11-15T00:00:00Z"

    project = await reader_client.get(f"/api/v1/projects/{key}/links/?since=2026-11-15")
    assert project.status_code == 200, project.text
    assert {e["kind"] for e in project.json()["edges"]} == {"wiki_link"}


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ("since=2026-11-16&until=2026-11-14", "until"),
        ("as_of=2026-11-15&since=2026-11-01", "as_of"),
        ("as_of=2026-11-15&until=2026-11-20", "as_of"),
        ("since=last-week", "since"),
    ],
)
async def test_a_bad_window_is_422_on_every_route(reader_client, db_session, world, query, field):
    root = await issue(db_session, world, world.home, "Root")
    key = world.home.key
    await page(db_session, world, world.home, "Overview")
    for url in (
        f"/api/v1/issues/{root.display_key}/links/?{query}",
        f"/api/v1/projects/{key}/wiki/overview/links/?{query}",
        f"/api/v1/links/?ref={root.display_key}&{query}",
        f"/api/v1/projects/{key}/links/?{query}",
    ):
        resp = await reader_client.get(url)
        assert resp.status_code == 422, (url, resp.text)
        assert resp.json()["errors"][0]["field"] == field


async def test_a_bad_window_says_nothing_about_a_hidden_or_missing_root(reader_client, db_session, world):
    secret = await issue(db_session, world, world.hidden, "Secret")
    hidden = await reader_client.get(f"/api/v1/issues/{secret.display_key}/links/?since=2026-11-16&until=2026-11-14")
    missing = await reader_client.get(f"/api/v1/issues/{world.home.key}-9999/links/?since=2026-11-16&until=2026-11-14")
    assert hidden.status_code == missing.status_code == 422
    assert hidden.json() == missing.json()
    good_hidden = await reader_client.get(f"/api/v1/issues/{secret.display_key}/links/?as_of=2026-11-15")
    good_missing = await reader_client.get(f"/api/v1/issues/{world.home.key}-9999/links/?as_of=2026-11-15")
    assert good_hidden.status_code == good_missing.status_code == 404
    missing_text = good_missing.text.replace(f"{world.home.key}-9999", "REF")
    assert good_hidden.text.replace(secret.display_key, "REF") == missing_text


async def test_a_private_issue_linked_inside_the_window_stays_hidden(reader_client, db_session, world):
    db = db_session
    root = await issue(db, world, world.home, "Root")
    secret = await issue(db, world, world.home, "Private neighbour", private=True)
    elsewhere = await issue(db, world, world.hidden, "Other project")
    await _early(db, root, secret, elsewhere)
    await _relate(db, root, secret, 10)
    await _relate(db, root, elsewhere, 10)

    for window in WINDOWS:
        for url in (
            f"/api/v1/issues/{root.display_key}/links/?{window}",
            f"/api/v1/links/?ref={root.display_key}&depth=2&{window}",
            f"/api/v1/projects/{world.home.key}/links/?{window}",
        ):
            resp = await reader_client.get(url)
            assert resp.status_code == 200, (url, resp.text)
            assert secret.display_key not in resp.text and "Private neighbour" not in resp.text, url
            assert elsewhere.display_key not in resp.text and "Other project" not in resp.text, url
            assert resp.json()["edges"] == [], url


async def test_dates_are_read_in_the_callers_time_zone(reader_client, db_session, world):
    world.reader.timezone = "Asia/Bangkok"
    await db_session.commit()
    root = await issue(db_session, world, world.home, "Root")
    resp = await reader_client.get(f"/api/v1/issues/{root.display_key}/links/?since=2026-11-15&until=2026-11-15")
    assert resp.json()["window"] == {"since": "2026-11-14T17:00:00Z", "until": "2026-11-15T17:00:00Z", "as_of": None}
    explicit = await reader_client.get(f"/api/v1/issues/{root.display_key}/links/?since=2026-11-15T00:00:00%2B00:00")
    assert explicit.json()["window"]["since"] == "2026-11-15T00:00:00Z"

    refs = await reader_client.post("/api/v1/refs/resolve/", json={"refs": [root.display_key], "since": "2026-11-15"})
    assert refs.status_code == 200, refs.text
    assert refs.json()["since"] == "2026-11-14T17:00:00Z"
    bad = await reader_client.post("/api/v1/refs/resolve/", json={"refs": [root.display_key], "since": "soon"})
    assert bad.status_code == 422
    assert bad.json()["errors"][0]["field"] == "since"
