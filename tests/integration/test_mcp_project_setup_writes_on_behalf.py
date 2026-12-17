"""A project's setup and wiki page tags over MCP, written by an agent acting for a person.

World: ``on_behalf_setup_world``, authenticated by API key as a real client
is. The version, sprint, tag and metadata schema tools and ``specivo_tag`` on
a wiki page give ``for_dana`` (person who only reads) the guard's tool error
and ``for_priya`` (person outside ``home``) "not found" for every write, both
audited, and nothing is stored, though the agents themselves hold the permissions. ``for_alex`` (for
a member) and ``loner`` (autonomous) work as before.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.ai_spend import specivo_ai_subscriptions
from specivo.mcp.register.metadata import (
    specivo_create_metadata_schema,
    specivo_delete_metadata_schema,
    specivo_update_metadata_schema,
)
from specivo.mcp.register.sprints import (
    specivo_complete_sprint,
    specivo_create_sprint,
    specivo_start_sprint,
    specivo_update_sprint,
)
from specivo.mcp.register.tags import specivo_create_tag, specivo_delete_tag, specivo_tag, specivo_update_tag
from specivo.mcp.register.versions import specivo_create_version, specivo_delete_version, specivo_update_version
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_rest import audited_permissions, refusal_text
from tests.integration.on_behalf_setup_world import (
    ADMIN_ALLOWED,
    ADMIN_BARRED,
    ALLOWED,
    BARRED,
    SCHEMA,
    Setup,
    build_setup_world,
    counts,
    issue_sprint,
    page_tag_names,
    stored_schema,
    stored_sprint,
    stored_tag,
    stored_version,
)
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup_world(db_session, "OPM")


async def _call(s: Setup, who: str, tool: Tool, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(s.w.keys[who])
    try:
        return await tool(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(db: AsyncSession, s: Setup, who: str, tool: Tool, **kwargs: Any) -> None:
    with pytest.raises(ToolError) as exc:
        await _call(s, who, tool, **kwargs)
    w = s.w
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)  # the failed call rolled the shared session back
    assert refusal_text(who) in str(exc.value), str(exc.value)


async def _refused_for(db: AsyncSession, s: Setup, who: str, permission: str) -> None:
    rows = await refusals(db, s.w.user(who))
    assert rows and {r.permission for r in rows} == audited_permissions(who, permission)


@pytest.mark.parametrize("who", BARRED)
async def test_version_tools_are_refused_when_the_person_may_not(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    before = await counts(db_session, s)
    await _refused(db_session, s, who, specivo_create_version, project_key=key, name="v2")
    await _refused(db_session, s, who, specivo_update_version, project_key=key, version_id=s.version_id, name="x")
    await _refused(db_session, s, who, specivo_delete_version, project_key=key, version_id=s.version_id)
    assert await counts(db_session, s) == before
    version = await stored_version(db_session, s.version_id)
    assert version is not None and version.name == "v1"
    await _refused_for(db_session, s, who, "manage_versions")


@pytest.mark.parametrize("who", ALLOWED)
async def test_version_tools_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    await _call(s, who, specivo_create_version, project_key=key, name="v2")
    await _call(s, who, specivo_update_version, project_key=key, version_id=s.version_id, name="renamed")
    version = await stored_version(db_session, s.version_id)
    assert version is not None and version.name == "renamed"
    await _call(s, who, specivo_delete_version, project_key=key, version_id=s.version_id)
    assert await stored_version(db_session, s.version_id) is None


async def test_version_tool_requires_instance_administration_to_retain_system_sharing(
    db_session: AsyncSession, setup: Setup
) -> None:
    version = await stored_version(db_session, setup.version_id)
    assert version is not None
    version.sharing = "system"
    await db_session.commit()
    params = {"project_key": setup.w.home.key, "version_id": setup.version_id, "name": "Refined plan"}

    with pytest.raises(ToolError, match="System-wide version sharing requires instance administrator rights"):
        await _call(setup, "for_alex", specivo_update_version, **params)
    await _call(setup, ADMIN_ALLOWED, specivo_update_version, **params)
    version = await stored_version(db_session, setup.version_id)
    assert version is not None and (version.name, version.sharing) == ("Refined plan", "system")


@pytest.mark.parametrize("who", BARRED)
async def test_sprint_tools_are_refused_when_the_person_may_not(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    before = await counts(db_session, s)
    planned, active = s.planned_sprint_id, s.active_sprint_id
    await _refused(db_session, s, who, specivo_create_sprint, project_key=key, name="Later")
    await _refused(db_session, s, who, specivo_update_sprint, project_key=key, sprint_id=planned, name="renamed")
    await _refused(db_session, s, who, specivo_start_sprint, project_key=key, sprint_id=planned)
    await _refused(db_session, s, who, specivo_complete_sprint, project_key=key, sprint_id=active)
    assert await counts(db_session, s) == before
    planned_row = await stored_sprint(db_session, planned)
    active_row = await stored_sprint(db_session, active)
    assert planned_row is not None and (planned_row.name, planned_row.status) == ("Next", "planned")
    assert active_row is not None and active_row.status == "active"
    assert await issue_sprint(db_session, s.w.seed_id) == active
    await _refused_for(db_session, s, who, "manage_sprints")


@pytest.mark.parametrize("who", ALLOWED)
async def test_sprint_tools_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    planned, active = s.planned_sprint_id, s.active_sprint_id
    await _call(s, who, specivo_create_sprint, project_key=key, name="Later")
    await _call(s, who, specivo_update_sprint, project_key=key, sprint_id=planned, name="renamed")
    await _call(s, who, specivo_complete_sprint, project_key=key, sprint_id=active)
    assert await issue_sprint(db_session, s.w.seed_id) is None
    await _call(s, who, specivo_start_sprint, project_key=key, sprint_id=planned)
    planned_row = await stored_sprint(db_session, planned)
    active_row = await stored_sprint(db_session, active)
    assert planned_row is not None and (planned_row.name, planned_row.status) == ("renamed", "active")
    assert active_row is not None and active_row.status == "completed"


@pytest.mark.parametrize("who", BARRED)
async def test_tag_vocabulary_tools_are_refused_when_the_person_may_not(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    before = await counts(db_session, s)
    await _refused(db_session, s, who, specivo_create_tag, project_key=key, name="fresh")
    await _refused(db_session, s, who, specivo_update_tag, project_key=key, tag_id=s.tag_id, name="renamed")
    await _refused(db_session, s, who, specivo_delete_tag, project_key=key, tag_id=s.tag_id)
    assert await counts(db_session, s) == before
    tag = await stored_tag(db_session, s.tag_id)
    assert tag is not None and tag.name == "kept"
    await _refused_for(db_session, s, who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_tag_vocabulary_tools_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    await _call(s, who, specivo_create_tag, project_key=key, name="fresh")
    await _call(s, who, specivo_update_tag, project_key=key, tag_id=s.tag_id, name="renamed")
    tag = await stored_tag(db_session, s.tag_id)
    assert tag is not None and tag.name == "renamed"
    await _call(s, who, specivo_delete_tag, project_key=key, tag_id=s.tag_id)
    assert await stored_tag(db_session, s.tag_id) is None


@pytest.mark.parametrize("who", BARRED)
async def test_metadata_schema_tools_are_refused_when_the_person_may_not(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    before = await counts(db_session, s)
    await _refused(db_session, s, who, specivo_create_metadata_schema, project_key=key, name="More", schema=SCHEMA)
    await _refused(
        db_session, s, who, specivo_update_metadata_schema, project_key=key, schema_id=s.schema_id, name="renamed"
    )
    await _refused(db_session, s, who, specivo_delete_metadata_schema, project_key=key, schema_id=s.schema_id)
    assert await counts(db_session, s) == before
    schema = await stored_schema(db_session, s.schema_id)
    assert schema is not None and schema.name == "Fields"
    await _refused_for(db_session, s, who, "manage_project")


@pytest.mark.parametrize("who", ALLOWED)
async def test_metadata_schema_tools_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s, key = setup, setup.w.home.key
    await _call(s, who, specivo_create_metadata_schema, project_key=key, name="More", schema=SCHEMA)
    await _call(s, who, specivo_update_metadata_schema, project_key=key, schema_id=s.schema_id, name="renamed")
    schema = await stored_schema(db_session, s.schema_id)
    assert schema is not None and schema.name == "renamed"
    await _call(s, who, specivo_delete_metadata_schema, project_key=key, schema_id=s.schema_id)
    assert await stored_schema(db_session, s.schema_id) is None


@pytest.mark.parametrize("who", BARRED)
async def test_wiki_page_tags_are_refused_when_the_person_may_not(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s = setup
    target = f"wiki:{s.w.home.key}/{s.w.page_slug}"
    before = await counts(db_session, s)
    for op, value in (("add", "fresh"), ("remove", "kept"), ("set", ["other"])):
        await _refused(db_session, s, who, specivo_tag, target_ref=target, op=op, value=value)
    assert await page_tag_names(db_session, s.w.page_id) == ["kept"]
    assert await counts(db_session, s) == before
    await _refused_for(db_session, s, who, "manage_wiki")


@pytest.mark.parametrize("who", ALLOWED)
async def test_wiki_page_tags_work_for_an_agent_of_a_member_and_an_autonomous_one(
    db_session: AsyncSession, setup: Setup, who: str
) -> None:
    s = setup
    target = f"wiki:{s.w.home.key}/{s.w.page_slug}"
    await _call(s, who, specivo_tag, target_ref=target, op="add", value="fresh")
    await _call(s, who, specivo_tag, target_ref=target, op="remove", value="kept")
    assert await page_tag_names(db_session, s.w.page_id) == ["fresh"]
    await _call(s, who, specivo_tag, target_ref=target, op="set", value=["set", "more"])
    assert await page_tag_names(db_session, s.w.page_id) == ["more", "set"]


async def test_reading_wiki_page_tags_is_not_a_write(setup: Setup) -> None:
    """``dana`` reads ``home``'s wiki: her agent lists the page's tags."""
    target = f"wiki:{setup.w.home.key}/{setup.w.page_slug}"
    assert "kept" in await _call(setup, "for_dana", specivo_tag, target_ref=target, op="get")


async def test_an_administrator_agent_is_held_to_its_person(db_session: AsyncSession, setup: Setup) -> None:
    """An administrator agent for ``dana`` (not an administrator) holds no admin rights; one for ``chief`` does."""
    s, key = setup, setup.w.home.key
    before = await counts(db_session, s)
    # A failed tool call rolls the shared session back: each refusal reloads the world, as ``_refused`` does.
    for tool, extra in (
        (specivo_create_version, {"name": "v2"}),
        (specivo_create_sprint, {"name": "Later"}),
        (specivo_create_tag, {"name": "fresh"}),
    ):
        with pytest.raises(ToolError) as exc:
            await _call(s, ADMIN_BARRED, tool, project_key=key, **extra)
        assert "not found" in str(exc.value).lower(), str(exc.value)  # no membership, no admin rights
        for row in (s.w.tracker, s.w.status, s.w.priority, *s.w.projects.values(), *s.w.users.values()):
            await db_session.refresh(row)
    assert await counts(db_session, s) == before
    await _call(s, ADMIN_ALLOWED, specivo_create_version, project_key=key, name="v2")
    assert (await counts(db_session, s))["versions"] == before["versions"] + 1


async def test_an_administrator_agent_for_a_non_admin_is_refused_admin_tools(
    db_session: AsyncSession, setup: Setup
) -> None:
    """Company AI plans are administrators' business: an admin agent for ``dana`` is refused, audited."""
    s = setup
    await _refused(db_session, s, ADMIN_BARRED, specivo_ai_subscriptions, op="list", company=True)
    rows = await refusals(db_session, s.w.user(ADMIN_BARRED))
    assert rows and {r.permission for r in rows} == {"admin"}
    await _call(s, ADMIN_ALLOWED, specivo_ai_subscriptions, op="list", company=True)
