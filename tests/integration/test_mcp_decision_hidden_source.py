"""``specivo_decisions`` update refuses replacing or clearing a source the caller, or its person, may not open.

The decision world under its own prefix: ``recorder`` may not open the private
issue ``secret``; ``manager`` may. ``agent_for_recorder`` is given the Manager
role here too, so it could open the issue itself, but the person it acts for
cannot, and the person's read rights decide.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.knowledge import specivo_decisions
from specivo.models.decision import Decision
from specivo.models.member import Member, MemberRole
from specivo.models.provenance import ORIGIN_PERSON
from specivo.models.role import Role
from specivo.services.permission_service import clear_role_cache
from tests.factories.decision import add_decision
from tests.integration.decision_world import World, build_world
from tests.integration.mcp_meeting_world import call, refused_fresh, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

PREFIX = "DHM"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, PREFIX)
    manager = await db_session.scalar(select(Role).where(Role.name == f"{PREFIX} Manager"))
    member = await db_session.scalar(
        select(Member).where(Member.user_id == w.user("agent_for_recorder").id, Member.project_id == w.project.id)
    )
    assert manager is not None and member is not None
    db_session.add(MemberRole(member_id=member.id, role_id=manager.id))
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def hidden_source(db: AsyncSession, w: World) -> Decision:
    made = await add_decision(
        db,
        project=w.project,
        author=w.user("manager"),
        origin=ORIGIN_PERSON,
        created_by_id=w.user("manager").id,
        title="Vendor choice",
        source_issue_id=w.issues["secret"].id,
    )
    await db.commit()
    return made


@pytest.mark.parametrize("who", ["recorder", "agent_for_recorder"])
@pytest.mark.parametrize("source", ["", "open"])
async def test_update_refuses_replacing_or_clearing_a_hidden_source(
    world: World, db_session: AsyncSession, who: str, source: str
) -> None:
    made = await hidden_source(db_session, world)
    made_id, number, secret_id = made.id, made.number, world.issues["secret"].id
    message = await refused_fresh(
        db_session,
        world,
        who,
        specivo_decisions,
        project_key=PREFIX,
        op="update",
        number=number,
        lock_version=1,
        title="Typed title",
        source=world.ref(source) if source else "",
    )
    assert "cannot change or clear this decision's source" in message
    assert world.ref("secret") not in message and "Secret vendor terms" not in message
    stored = await db_session.scalar(
        select(Decision).where(Decision.id == made_id).execution_options(populate_existing=True)
    )
    assert stored is not None
    assert stored.source_issue_id == secret_id and stored.title == "Vendor choice"


async def test_update_without_a_source_keeps_the_hidden_one(world: World, db_session: AsyncSession) -> None:
    made = await hidden_source(db_session, world)
    out = await call(
        world,
        "recorder",
        specivo_decisions,
        project_key=PREFIX,
        op="update",
        number=made.number,
        lock_version=1,
        title="Vendor choice, revised",
    )
    assert "Vendor choice, revised" in out and world.ref("secret") not in out
    await db_session.refresh(made)
    assert made.source_issue_id == world.issues["secret"].id


async def test_a_caller_who_may_open_the_source_replaces_it(world: World, db_session: AsyncSession) -> None:
    made = await hidden_source(db_session, world)
    out = await call(
        world,
        "manager",
        specivo_decisions,
        project_key=PREFIX,
        op="update",
        number=made.number,
        lock_version=1,
        source=world.ref("open"),
    )
    assert f"Source: issue {world.ref('open')}" in out


async def test_an_agent_whose_person_may_open_the_source_replaces_it(world: World, db_session: AsyncSession) -> None:
    made = await add_decision(
        db_session,
        project=world.project,
        author=world.user("recorder"),
        origin=ORIGIN_PERSON,
        created_by_id=world.user("recorder").id,
        source_issue_id=world.issues["open"].id,
    )
    await db_session.commit()
    out = await call(
        world,
        "agent_for_recorder",
        specivo_decisions,
        project_key=PREFIX,
        op="update",
        number=made.number,
        lock_version=1,
        source=world.page_ref,
    )
    assert "Source: " in out and world.page_ref in out
