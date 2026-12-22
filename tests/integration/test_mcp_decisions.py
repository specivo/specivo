"""``specivo_decisions`` (toolset ``knowledge``): every op, its text, a project-limited key, provenance and audit.

The tool is called through its registered function as non-admin users with
their own API keys, so the key's project limit, the agent session and the
acting principal are bound as for a real client.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import specivo_decisions
from specivo.models.decision import Decision
from specivo.testing.untrusted import block_lines
from tests.integration.decision_world import World, build_world
from tests.integration.mcp_meeting_world import audit_rows, call, refused, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "DLM")
    w.user("recorder").timezone = "Asia/Bangkok"
    await db_session.commit()
    return w


async def _op(w: World, who: str, op: str, **kwargs: Any) -> str:
    return await call(w, who, specivo_decisions, project_key=w.prefix, op=op, **kwargs)


async def test_create_get_list_and_update(world: World) -> None:
    created = await _op(
        world,
        "recorder",
        "create",
        title="Use PostgreSQL",
        statement="We keep one shared database server.",
        rationale="It is what we run.",
        decided_on="2026-12-01",
        deciders=["user:dlm_recorder", "Nok Sriwan"],
        source=world.ref("open"),
    )
    assert created.startswith("Recorded.\ndecision:DLM/1 [accepted] 2026-12-01 Use PostgreSQL")
    assert "Deciders: dlm_recorder (DLM recorder), Nok Sriwan" in created
    assert f"Source: issue {world.ref('open')} Pick the database" in created
    assert "Recorded by " in created
    assert "(Asia/Bangkok)" in created
    assert "We keep one shared database server." in block_lines(created)

    listed = await _op(world, "reader", "list", status="current")
    assert listed.splitlines() == [
        "Decisions in DLM: 1 of 1 (offset 0)",
        "decision:DLM/1 [accepted] 2026-12-01 Use PostgreSQL",
    ]
    assert "No decisions found." in await _op(world, "reader", "list", q="nothing like it")

    updated = await _op(world, "recorder", "update", number=1, lock_version=1, status="proposed", rationale="")
    assert updated.startswith("decision:DLM/1 [proposed]")
    assert "rationale" not in updated.split("lock_version", 1)[1].split("Recorded", 1)[0]
    stale = await refused(
        world, "recorder", specivo_decisions, project_key="DLM", op="update", number=1, lock_version=1, title="x"
    )
    assert "changed by someone else" in stale


async def test_supersede_link_and_unlink(world: World) -> None:
    await _op(world, "recorder", "create", title="One", statement="x")
    await _op(world, "recorder", "create", title="Two", statement="y")
    old = await _op(world, "recorder", "supersede", number=1, by=2)
    assert old.startswith("decision:DLM/1 [superseded]")
    assert "Superseded by: decision:DLM/2" in old
    assert "Supersedes: decision:DLM/1" in await _op(world, "recorder", "get", number=2)
    cycle = await refused(world, "recorder", specivo_decisions, project_key="DLM", op="supersede", number=2, by=1)
    assert "superseded by this one" in cycle

    linked = await _op(world, "recorder", "link", number=2, link_type="implemented_by", other_ref=world.ref("open"))
    assert f"implemented_by {world.ref('open')}" in linked
    await _op(world, "recorder", "link", number=2, link_type="relates", other_ref=world.page_ref)
    removed = await _op(world, "recorder", "unlink", number=2, other_ref=world.page_ref)
    assert removed.startswith("Removed link #")
    assert world.page_ref not in removed.split("\n", 1)[1]


async def test_unlink_by_target_requires_the_type_when_the_target_has_two_links(world: World) -> None:
    await _op(world, "recorder", "create", title="Record the rollout", statement="Start with the pilot.")
    target = world.ref("open")
    for link_type in ("implemented_by", "relates"):
        await _op(world, "recorder", "link", number=1, link_type=link_type, other_ref=target)

    message = await refused(
        world, "recorder", specivo_decisions, project_key=world.prefix, op="unlink", number=1, other_ref=target
    )

    assert "give link_type or link_id" in message
    shown = await _op(world, "recorder", "get", number=1)
    assert f"implemented_by {target}" in shown and f"relates {target}" in shown


async def test_unknown_op_and_missing_arguments(world: World) -> None:
    assert "needs title" in await refused(
        world, "recorder", specivo_decisions, project_key="DLM", op="create", statement="x"
    )
    assert "needs number" in await refused(world, "recorder", specivo_decisions, project_key="DLM", op="get")


async def test_list_refuses_an_unknown_status(world: World) -> None:
    message = await refused(world, "reader", specivo_decisions, project_key="DLM", op="list", status="done")
    assert "status" in message


async def test_reader_cannot_write_and_outsider_sees_no_project(world: World) -> None:
    await _op(world, "recorder", "create", title="Use PostgreSQL", statement="x")
    assert "permission" in await refused(
        world, "reader", specivo_decisions, project_key="DLM", op="create", title="t", statement="s"
    )
    for who in ("outsider", "scoped"):
        message = await refused(world, who, specivo_decisions, project_key="DLM", op="get", number=1)
        assert "Project 'DLM' not found" in message
        assert "Use PostgreSQL" not in message
    unknown = await refused(world, "outsider", specivo_decisions, project_key="ZZQ", op="get", number=1)
    assert unknown.replace("ZZQ", "DLM") == (
        await refused(world, "outsider", specivo_decisions, project_key="DLM", op="get", number=1)
    )


async def test_agent_provenance_and_audit(world: World, db_session: AsyncSession) -> None:
    # Read before any call: a refused call rolls the shared session back and expires the rows.
    recorder_id, agent_id, loner_id, project_id = (
        world.user("recorder").id,
        world.user("agent_for_recorder").id,
        world.user("loner").id,
        world.project.id,
    )
    text = await _op(world, "agent_for_recorder", "create", title="Use PostgreSQL", statement="x")
    assert "on behalf of dlm_recorder" in text
    autonomous = await _op(world, "loner", "create", title="Nightly builds", statement="y")
    assert "(autonomous)" in autonomous
    refusal = await refused(
        world, "agent_for_reader", specivo_decisions, project_key="DLM", op="create", title="t", statement="s"
    )
    assert "works for may not make this change" in refusal

    rows = await audit_rows(db_session, agent_id)
    created = [r for r in rows if r.event_type == "decision_created"]
    assert len(created) == 1
    assert created[0].details["source"] == "mcp"
    assert created[0].details["on_behalf_of"] == recorder_id
    accesses = [r for r in rows if r.event_type == "resource_access" and r.details.get("tool") == "specivo_decisions"]
    assert accesses and accesses[0].details["op"] == "create"
    loner = await audit_rows(db_session, loner_id, "decision_created")
    assert loner[0].details["autonomous"] is True

    stored = (await db_session.execute(select(Decision).where(Decision.project_id == project_id))).scalars()
    origins = {d.title: d.origin for d in stored}
    assert origins == {"Use PostgreSQL": "agent", "Nightly builds": "agent"}


async def test_a_persons_key_records_origin_agent_by_that_person(world: World, db_session: AsyncSession) -> None:
    await _op(world, "recorder", "create", title="Use PostgreSQL", statement="x")
    decision = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert decision is not None
    assert (decision.origin, decision.created_by_id) == ("agent", world.user("recorder").id)
