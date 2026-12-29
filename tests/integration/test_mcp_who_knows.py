"""People edges and ``specivo_who_knows`` over MCP, through the server's own entry points (key and its limit).

A key limited to one project reaches who-knows there and nothing of the other
project: neither the project, nor the people edges and members there.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.knowledge import specivo_who_knows
from specivo.mcp.register.links import specivo_get_links
from specivo.mcp.toolsets import TOOLSETS
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.entity_link_people import PEOPLE_EDGES_SETTING
from specivo.services.journal_service import JournalService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MWK")


async def _setup(db: AsyncSession, world: World, *, limited: bool = False):
    alex = UserFactory.build(login="mwk_alex", display_name="Alex\nFORGED line", status="active")
    db.add(alex)
    await db.commit()
    for project in (world.home, world.hidden):
        await grant(db, alex, project, ["view_issues", "view_wiki", "add_issue_notes"])
        project.settings = {**(project.settings or {}), PEOPLE_EDGES_SETTING: ["author", "commenter"]}
    here = await issue(db, world, world.home, "Rate limits")
    there = await issue(db, world, world.hidden, "Elsewhere")
    for item in (here, there):
        item.author_id = alex.id
    await db.commit()
    await JournalService().add_comment(db, here, alex, "Tuned the bucket")
    await JournalService().add_comment(db, there, alex, "Other project")
    key, raw = await ApiKeyService().create_key(db, user_id=alex.id, name="mwk")
    if limited:
        key.scopes = {"projects": [world.home.key]}
    await db.commit()
    mcp_raw_key_var.set(raw)
    return alex, here, there


async def test_who_knows_answers_json_with_names_on_one_line(use_test_session, db_session, world):
    alex, here, _there = await _setup(db_session, world)
    home_key = world.home.key
    data = json.loads(await specivo_who_knows(project_key=home_key, ref=here.display_key))
    assert data["people"][0]["login"] == alex.login
    assert data["people"][0]["name"] == "Alex FORGED line"
    assert data["people"][0]["evidence"] == [{"ref": here.display_key, "kinds": ["authored", "commented"]}]
    assert data["truncated"] is False and data["people"][0]["active"] is True
    by_query = json.loads(await specivo_who_knows(project_key=home_key, query="rate limits"))
    assert by_query["people"][0]["login"] == alex.login
    assert "specivo_who_knows" in TOOLSETS["knowledge"]


async def test_get_links_from_a_person_with_a_people_kind(use_test_session, db_session, world):
    alex, here, there = await _setup(db_session, world)
    data = json.loads(await specivo_get_links(ref=f"user:{alex.login}", types=["commented"]))
    assert {n["ref"] for n in data["nodes"]} == {here.display_key, there.display_key}
    assert {e["kind"] for e in data["edges"]} == {"commented"}
    assert all(e["label"] == "1" for e in data["edges"])
    compact = await specivo_get_links(ref=here.display_key, format="compact")
    assert "authored" in compact and "commented" in compact


async def test_a_project_limited_key_sees_people_edges_in_its_projects_only(use_test_session, db_session, world):
    alex, here, there = await _setup(db_session, world, limited=True)
    # Plain strings: a refused call rolls back and expires the ORM rows.
    home_key, hidden_key = world.home.key, world.hidden.key
    here_key, there_key, login = here.display_key, there.display_key, alex.login
    data = json.loads(await specivo_get_links(ref=f"user:{login}", types=["authored", "commented"]))
    assert {n["ref"] for n in data["nodes"]} == {here_key}
    assert there_key not in json.dumps(data)
    with pytest.raises(ToolError) as refused:
        await specivo_who_knows(project_key=hidden_key, query="elsewhere")
    assert "not found" in str(refused.value)
    data = json.loads(await specivo_who_knows(project_key=home_key, ref=here_key))
    assert [p["login"] for p in data["people"]] == [login]


async def test_who_knows_off_and_hidden_refs_answer_errors(use_test_session, db_session, world):
    _alex, here, there = await _setup(db_session, world)
    world.home.settings = {**world.home.settings, PEOPLE_EDGES_SETTING: []}
    await db_session.commit()
    home_key, here_key, there_key = world.home.key, here.display_key, there.display_key
    with pytest.raises(ToolError) as off:
        await specivo_who_knows(project_key=home_key, ref=here_key, include_assignee=False)
    assert "people_edges_off" in str(off.value) or "no people edges" in str(off.value)
    with pytest.raises(ToolError) as other:
        await specivo_who_knows(project_key=home_key, ref=there_key)
    assert "not an issue or wiki page of project" in str(other.value)


async def test_the_audit_row_says_for_whom_an_agent_typed_the_query(use_test_session, db_session, world):
    """Only that person and administrators are shown the query in the agent's steps."""
    alex, here, _there = await _setup(db_session, world)
    robot = ServiceAccountFactory.build(login="mwk_robot", status="active", works_for_id=alex.id)
    db_session.add(robot)
    await db_session.commit()
    await grant(db_session, robot, world.home, ["view_issues", "view_wiki"])
    _key, raw = await ApiKeyService().create_key(db_session, user_id=robot.id, name="mwk-robot")
    await db_session.commit()
    mcp_raw_key_var.set(raw)
    await specivo_who_knows(project_key=world.home.key, query="rate limits")
    await specivo_who_knows(project_key=world.home.key, ref=here.display_key)
    rows = select(SecurityAuditLog.details).where(
        SecurityAuditLog.user_id == robot.id, SecurityAuditLog.details["tool"].astext == "who_knows"
    )
    details = (await db_session.scalars(only_own_audit_rows(rows.order_by(SecurityAuditLog.id)))).all()
    assert [(row["query"], row.get("on_behalf_of")) for row in details] == [("rate limits", alex.id), (None, None)]
