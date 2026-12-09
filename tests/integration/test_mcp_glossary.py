"""``specivo_glossary`` (toolset ``knowledge``): every op, its text, a project-limited key, "on behalf of"
and audit rows.

The tool is called through its registered function as non-admin users with their own API keys, so
the key's project limit, the agent session and the acting principal are bound as for a real client.
No AI provider is configured.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import specivo_glossary
from specivo.models.concept import EntityConcept
from specivo.services.concept_extraction import ENABLED_SETTING
from specivo.testing.untrusted import block_lines
from tests.integration.glossary_world import World, build_glossary_world, extracted
from tests.integration.mcp_meeting_world import audit_rows, call, refused, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_glossary_world(db_session, "GLM")
    w.user("recorder").timezone = "Asia/Bangkok"
    await db_session.commit()
    return w


async def _op(w: World, who: str, op: str, **kwargs: Any) -> str:
    return await call(w, who, specivo_glossary, project_key=w.prefix, op=op, **kwargs)


async def test_create_get_list_update_archive_restore(world: World) -> None:
    created = await _op(
        world,
        "recorder",
        "create",
        name="Single sign-on",
        aliases=["SSO", "OIDC login", "CI"],
        match_case_aliases=["CI"],
        description="Signing in once for every tool.",
    )
    assert created.startswith("Created.\n#")
    assert "Single sign-on [term] curated; 0 mentions" in created
    assert "Aliases: SSO, OIDC login, CI (match case)" in created
    assert "Ref: concept:GLM/single sign-on" in created
    assert "(Asia/Bangkok)" in created
    assert "Signing in once for every tool." in block_lines(created)

    by_alias = await _op(world, "reader", "get", concept="oidc LOGIN")
    assert "Single sign-on" in by_alias.splitlines()[0]
    listed = await _op(world, "reader", "list", q="sso")
    assert listed.splitlines()[0] == "Glossary of GLM: 1 of 1 (offset 0)"
    assert "aliases: SSO, OIDC login, CI (match case)" in listed

    updated = await _op(world, "recorder", "update", concept="sso", add_aliases=["Login portal"], remove_aliases=["CI"])
    assert "Aliases: SSO, OIDC login, Login portal" in updated
    cleared = await _op(world, "recorder", "update", concept="sso", description="")
    assert "Signing in once" not in cleared

    assert (await _op(world, "recorder", "archive", concept="sso")).startswith("Archived #")
    assert "No concepts found." in await _op(world, "reader", "list")
    assert "archived" in (await _op(world, "reader", "list", archived=True)).splitlines()[1]
    restored = await _op(world, "recorder", "restore", concept="Single sign-on")
    assert "curated;" in restored.splitlines()[0]


async def test_promote_and_merge(world: World, db_session: AsyncSession) -> None:
    await _op(world, "recorder", "create", name="Single sign-on", aliases=["SSO"])
    await extracted(db_session, world, "Login flow", "login flow", {"open": 0.9})
    await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    world.project.settings = {**(world.project.settings or {}), ENABLED_SETTING: True}
    await db_session.commit()

    assert "extracted; 1 mentions" in await _op(world, "reader", "list", curated=False)
    not_curated = await refused(
        world, "recorder", specivo_glossary, project_key="GLM", op="update", concept="Release train", kind="term"
    )
    assert "Promote the extracted concept" in not_curated
    promoted = await _op(world, "recorder", "promote", concept="Release train")
    assert "Release train [feature] curated" in promoted
    merged = await _op(world, "recorder", "merge", concept="login flow", into="sso")
    assert merged.startswith("Merged #")
    assert "Aliases: SSO, Login flow" in merged
    assert "1 mentions" in merged.splitlines()[1]


async def test_unknown_concept_missing_arguments_and_clashes(world: World) -> None:
    await _op(world, "recorder", "create", name="Single sign-on", aliases=["SSO"])
    assert "needs name" in await refused(world, "recorder", specivo_glossary, project_key="GLM", op="create")
    assert "needs concept" in await refused(world, "reader", specivo_glossary, project_key="GLM", op="get")
    assert "Concept not found" in await refused(
        world, "reader", specivo_glossary, project_key="GLM", op="get", concept="nothing like it"
    )
    clash = await refused(
        world, "recorder", specivo_glossary, project_key="GLM", op="create", name="Login", aliases=["ｓｓｏ"]
    )
    assert "Single sign-on" in clash


async def test_reader_cannot_write_and_a_limited_key_sees_no_project(world: World) -> None:
    await _op(world, "recorder", "create", name="Single sign-on")
    assert "permission" in await refused(
        world, "reader", specivo_glossary, project_key="GLM", op="create", name="Audit log"
    )
    for who in ("outsider", "scoped"):
        message = await refused(world, who, specivo_glossary, project_key="GLM", op="list")
        assert "Project 'GLM' not found" in message
        assert "Single sign-on" not in message
    # The limited key reaches its own project.
    assert "Glossary of GLMB" in await call(world, "scoped", specivo_glossary, project_key="GLMB", op="list")


async def test_promote_through_a_persons_key_shows_on_behalf_of_and_is_audited(
    world: World, db_session: AsyncSession
) -> None:
    recorder_id = world.user("recorder").id
    agent_id = world.user("agent_for_recorder").id
    project_id = world.project.id
    await extracted(db_session, world, "Release train", "release train", {"open": 0.9})
    world.project.settings = {**(world.project.settings or {}), ENABLED_SETTING: True}
    await db_session.commit()

    promoted = await _op(world, "recorder", "promote", concept="release train")
    assert "on behalf of glm_recorder" in promoted
    created = await _op(world, "agent_for_recorder", "create", name="Audit log")
    assert "on behalf of glm_recorder" in created
    refusal = await refused(
        world, "agent_for_reader", specivo_glossary, project_key="GLM", op="create", name="Nightly build"
    )
    assert "works for may not make this change" in refusal

    stored = {
        c.name: c
        for c in (
            await db_session.execute(select(EntityConcept).where(EntityConcept.project_id == project_id))
        ).scalars()
    }
    assert stored["Release train"].curated_by_id == recorder_id
    assert stored["Release train"].curated_on_behalf_of_id == recorder_id
    assert stored["Release train"].curated_origin == "agent"
    assert stored["Audit log"].curated_by_id == agent_id
    assert stored["Audit log"].curated_on_behalf_of_id == recorder_id
    assert "Nightly build" not in stored

    promotions = await audit_rows(db_session, recorder_id, "glossary_concept_promoted")
    assert len(promotions) == 1
    details = promotions[0].details
    assert details["source"] == "mcp" and details["on_behalf_of"] == recorder_id
    assert "agent_session" in details
    accesses = [
        r
        for r in await audit_rows(db_session, agent_id)
        if r.event_type == "resource_access" and r.details.get("tool") == "specivo_glossary"
    ]
    assert accesses and accesses[0].details["op"] == "create"
    created_rows = await audit_rows(db_session, agent_id, "glossary_concept_created")
    assert created_rows[0].details["on_behalf_of"] == recorder_id
    assert "Audit log" not in str(created_rows[0].details)
