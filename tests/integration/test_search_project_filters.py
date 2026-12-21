"""Search project filters narrow the reader's existing visibility."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from mcp import Client
from sqlalchemy import delete

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.server import mcp
from specivo.models.project import EnabledModule, ProjectKeyAlias
from tests.integration.decision_world import _issue, build_world, call
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_URL = "/api/v1/search/"
_PARAMS = {"q": "capybara", "mode": "keyword", "scope": "issues"}


@pytest.fixture
async def search_world(db_session):
    world = await build_world(db_session, "SPF")
    seed = world.issues["open"]
    lookups = (seed.tracker_id, seed.status_id, seed.priority_id)
    for project in (world.project, world.other, world.hidden):
        await _issue(db_session, project, 10, world.user("manager"), lookups, subject="Capybara checklist")
    await _issue(
        db_session, world.project, 11, world.user("manager"), lookups, subject="Capybara draft", is_private=True
    )
    await db_session.commit()
    return world


@pytest.mark.parametrize(
    ("who", "hits"),
    [
        ("reader", {"SPF-10"}),
        ("agent_for_reader", {"SPF-10"}),
        ("admin", {"SPF-10", "SPF-11", "SPFB-10"}),
        ("scoped", {"SPFB-10"}),
    ],
)
async def test_rest_repeated_project_keys(client, search_world, who, hits):
    response = await call(
        client, search_world, who, "GET", _URL, params={**_PARAMS, "project_keys": ["spf", "SPFB", "SPF"]}
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert {hit["title"] for hit in result["items"]} == hits
    assert result["total_count"] == len(hits)


@pytest.mark.parametrize(("who", "hidden"), [("reader", "SPFH"), ("agent_for_reader", "SPFB"), ("scoped", "SPF")])
async def test_rest_unreachable_project_is_indistinguishable_from_missing(client, search_world, who, hidden):
    async def search(key):
        return await call(client, search_world, who, "GET", _URL, params={**_PARAMS, "project_keys": [key]})

    missing, unreachable = await search("UNKNOWN"), await search(hidden)
    assert missing.status_code == unreachable.status_code == 422
    assert missing.json()["errors"] == unreachable.json()["errors"]


async def test_rest_selected_project_still_needs_its_module(client, db_session, search_world):
    await db_session.execute(
        delete(EnabledModule).where(
            EnabledModule.project_id == search_world.other.id, EnabledModule.name == "issue_tracking"
        )
    )
    response = await call(
        client, search_world, "admin", "GET", _URL, params={**_PARAMS, "project_keys": ["SPF", "SPFB"]}
    )

    assert response.status_code == 200, response.text
    assert {hit["title"] for hit in response.json()["items"]} == {"SPF-10", "SPF-11"}


@pytest.mark.parametrize("comma_separated", [False, True])
async def test_rest_rejects_more_than_50_project_keys(client, search_world, comma_separated):
    keys = ["SPF"] * 50 + ["SPFB"]
    project_keys = ",".join(keys) if comma_separated else keys
    response = await call(client, search_world, "admin", "GET", _URL, params={**_PARAMS, "project_keys": project_keys})

    assert response.status_code == 422, response.text


@asynccontextmanager
async def _mcp_as(raw_key):
    token = mcp_raw_key_var.set(raw_key)
    try:
        async with Client(mcp) as client:
            yield client
    finally:
        mcp_raw_key_var.reset(token)


@pytest.mark.serial
@pytest.mark.usefixtures("use_test_session")
async def test_mcp_project_list_and_strict_arguments(search_world):
    args = {"query": "capybara", "mode": "keyword", "scope": "issues"}
    async with _mcp_as(search_world.keys["admin"]) as client:
        result = await client.call_tool(
            "specivo_search", {**args, "project_key": "SPFH", "project_keys": ["SPF", "SPFB"]}
        )
        assert not result.is_error, result.content
        body = result.content[0].text
        assert "SPF-10" in body and "SPFB-10" in body
        assert "SPF-11" in body and "SPFH-10" not in body
        for invalid in ({"project_keys": "SPF"}, {"projects": ["SPF"]}):
            refused = await client.call_tool("specivo_search", {**args, **invalid})
            assert refused.is_error

    async with _mcp_as(search_world.keys["scoped"]) as client:
        result = await client.call_tool("specivo_search", {**args, "project_keys": ["SPFB"]})
        assert not result.is_error and "SPFB-10" in result.content[0].text
        for key in ("SPF", "UNKNOWN"):
            refused = await client.call_tool("specivo_search", {**args, "project_keys": ["SPFB", key]})
            assert refused.is_error and f"Project '{key}' not found" in refused.content[0].text


@pytest.mark.serial
@pytest.mark.usefixtures("use_test_session")
@pytest.mark.parametrize("keys", [["SPF"] * 51, ["X" * 129]])
async def test_mcp_rejects_oversized_project_filters(search_world, keys):
    async with _mcp_as(search_world.keys["admin"]) as client:
        result = await client.call_tool("specivo_search", {"query": "capybara", "project_keys": keys})

    assert result.is_error
    assert "validation error" in result.content[0].text.lower()


@pytest.mark.serial
@pytest.mark.usefixtures("use_test_session")
async def test_mcp_refusal_names_the_key_as_typed(db_session, search_world):
    # The scoped key cannot reach SPF; a retired key and a lower-case key must not name it.
    db_session.add(
        ProjectKeyAlias(
            project_id=search_world.project.id, old_key="SPFOLD", renamed_by_id=search_world.user("manager").id
        )
    )
    await db_session.commit()
    args = {"query": "capybara", "mode": "keyword", "scope": "issues"}
    async with _mcp_as(search_world.keys["scoped"]) as client:
        for key in ("spfold", "spf", "nosuchkey"):
            refused = await client.call_tool("specivo_search", {**args, "project_keys": [key]})
            text = refused.content[0].text
            assert refused.is_error and f"Project '{key}' not found" in text
            assert "'SPF'" not in text
