"""REST: ``GET /api/v1/context-pack/``: parameters, the not-found answer, project-limited keys and the window."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.relation import IssueRelation
from tests.integration.link_graph_helpers import grant, issue, page, rebuild
from tests.integration.link_review_helpers import READING, Cast, build_cast, use_browser, use_key

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/context-pack/"


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "CPA")


async def _root(db: AsyncSession, cast: Cast):
    """A root in the home project linked to a page there and to an issue of the other project."""
    world = cast.world
    root = await issue(db, world, world.home, "Root", "See [[Spec page]].")
    await page(db, world, world.home, "Spec page", "Spec text.")
    elsewhere = await issue(db, world, world.hidden, "Elsewhere", "In the other project.")
    db.add(IssueRelation(issue_from_id=root.id, issue_to_id=elsewhere.id, relation_type="relates", origin="person"))
    await db.commit()
    await rebuild(db, root)
    await grant(db, cast.alex, world.hidden, READING)
    return root, elsewhere


async def test_json_answer_and_its_sections(client, db_session, cast):
    root, elsewhere = await _root(db_session, cast)
    await use_browser(client, cast.alex)
    resp = await client.get(URL, params={"ref": root.display_key})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["subject"]["ref"] == root.display_key and data["budget_tokens"] == 4000
    names = [s["name"] for s in data["sections"]]
    assert names == ["specs", "decisions", "issues", "passages", "glossary", "people"]
    specs = data["sections"][0]["items"]
    assert [i["ref"] for i in specs] == [f"wiki:{cast.world.home.key}/spec-page"]
    assert specs[0]["why"] == ["wiki_link"] and specs[0]["excerpt"] == "Spec text."
    assert [i["ref"] for i in data["sections"][2]["items"]] == [elsewhere.display_key]

    resp = await client.get(URL, params={"ref": root.display_key, "sections": "specs,people"})
    assert [s["name"] for s in resp.json()["sections"]] == ["specs", "people"]


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"budget_tokens": 499}, "budget_tokens"),
        ({"budget_tokens": 20_001}, "budget_tokens"),
        ({"sections": "specs,bogus"}, "sections"),
        ({"as_of": "yesterday"}, "as_of"),
    ],
)
async def test_parameters_are_checked(client, db_session, cast, params, field):
    root, _elsewhere = await _root(db_session, cast)
    await use_browser(client, cast.alex)
    resp = await client.get(URL, params={"ref": root.display_key, **params})
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == field


async def test_the_budget_bounds_are_accepted(client, db_session, cast):
    root, _elsewhere = await _root(db_session, cast)
    await use_browser(client, cast.alex)
    for budget in (500, 20_000):
        resp = await client.get(URL, params={"ref": root.display_key, "budget_tokens": budget})
        assert resp.status_code == 200 and resp.json()["used_tokens"] <= budget


async def test_a_malformed_ref_is_422_and_a_hidden_one_404_like_a_missing_one(client, db_session, cast):
    root, _elsewhere = await _root(db_session, cast)
    secret = await issue(db_session, cast.world, cast.world.home, "Secret", private=True)
    await use_browser(client, cast.priya)
    assert (await client.get(URL, params={"ref": "tag:CPAH/x"})).status_code == 422
    assert (await client.get(URL, params={"ref": f"{root.display_key}#3"})).status_code == 422
    hidden = await client.get(URL, params={"ref": secret.display_key})
    missing = await client.get(URL, params={"ref": f"{cast.world.home.key}-9999"})
    other = await client.get(URL, params={"ref": f"wiki:{cast.world.hidden.key}/anything"})
    assert hidden.status_code == missing.status_code == other.status_code == 404
    codes = {r.json()["errors"][0]["code"] for r in (hidden, missing, other)}
    assert codes == {"not_found"}


async def test_a_project_limited_key_sees_only_its_projects(client, db_session, cast):
    root, elsewhere = await _root(db_session, cast)
    await use_key(client, db_session, cast.alex, scopes={"projects": [cast.world.home.key]})
    resp = await client.get(URL, params={"ref": root.display_key, "budget_tokens": 20_000})
    assert resp.status_code == 200, resp.text
    assert elsewhere.display_key not in resp.text
    issues = next(s for s in resp.json()["sections"] if s["name"] == "issues")
    assert issues["items"] == [] and issues["omitted"] == 0

    outside = await client.get(URL, params={"ref": elsewhere.display_key})
    missing = await client.get(URL, params={"ref": f"{cast.world.hidden.key}-9999"})
    assert outside.status_code == missing.status_code == 404
    assert outside.json()["errors"][0]["code"] == missing.json()["errors"][0]["code"]


async def test_as_of_is_echoed_and_applied(client, db_session, cast):
    root, _elsewhere = await _root(db_session, cast)
    await use_browser(client, cast.alex)
    resp = await client.get(URL, params={"ref": root.display_key, "as_of": "2000-01-01"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["as_of_semantics"] == "created_before" and "as_of" in data["window"]
    assert all(not s["items"] for s in data["sections"] if s["name"] != "people")


async def test_an_anonymous_request_is_refused(client, db_session, cast):
    root, _elsewhere = await _root(db_session, cast)
    resp = await client.get(URL, params={"ref": root.display_key})
    assert resp.status_code == 401
