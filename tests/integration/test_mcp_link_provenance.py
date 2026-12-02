"""Provenance of relations made over MCP, through the server's own tool entry point.

The key is authenticated and the acting principal bound exactly as for a real
client: a person's key records origin ``agent`` with the key, the agent
session and the person; a service account that works for nobody is
autonomous. The principal is dropped after each call, so a second call with
another key does not inherit it. A relation given in reverse is recorded in
each issue's history from that issue's side.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.relations import specivo_add_relation
from specivo.models.agent_session import AgentSession
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_service import ApiKeyService
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import build_world, grant, issue
from tests.integration.relation_history_helpers import REVERSED, SIDES, relation_history

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


async def _raw_key(db: AsyncSession, user: User) -> tuple[int, str]:
    key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    return key.id, raw


async def _relation(db: AsyncSession, from_id: int, to_id: int) -> IssueRelation:
    db.expire_all()
    return (
        await db.execute(
            select(IssueRelation).where(IssueRelation.issue_from_id == from_id, IssueRelation.issue_to_id == to_id)
        )
    ).scalar_one()


async def test_mcp_records_the_agent_and_does_not_leak_into_the_next_call(use_test_session, db_session):
    world = await build_world(db_session, "LPM")
    alex = UserFactory.build(login="lpm_alex", status="active")
    loner = ServiceAccountFactory.build(login="lpm_loner", status="active")
    db_session.add_all([alex, loner])
    await db_session.commit()
    for user in (alex, loner):
        await grant(db_session, user, world.home, ["view_issues", "manage_issue_relations"])
    a, b, c = [await issue(db_session, world, world.home, name) for name in ("Anchor", "Buoy", "Chart")]
    ids = {name: item.id for name, item in (("a", a), ("b", b), ("c", c))}
    refs = {name: item.display_key for name, item in (("a", a), ("b", b), ("c", c))}
    alex_id, loner_id = alex.id, loner.id
    alex_key, alex_raw = await _raw_key(db_session, alex)
    loner_key, loner_raw = await _raw_key(db_session, loner)

    mcp_raw_key_var.set(alex_raw)
    await specivo_add_relation(issue_ref=refs["a"], issue_to_key=refs["b"], relation_type="blocks")
    assert acting_principal.current() is None

    mcp_raw_key_var.set(loner_raw)
    await specivo_add_relation(issue_ref=refs["b"], issue_to_key=refs["c"], relation_type="blocks")
    assert acting_principal.current() is None

    by_alex = await _relation(db_session, ids["a"], ids["b"])
    assert (by_alex.origin, by_alex.created_by_id, by_alex.created_via_api_key_id) == ("agent", alex_id, alex_key)
    assert (by_alex.created_on_behalf_of_id, by_alex.created_autonomous) == (alex_id, False)
    agent_session = await db_session.get(AgentSession, by_alex.created_agent_session_id)
    assert agent_session is not None and agent_session.api_key_id == alex_key

    by_loner = await _relation(db_session, ids["b"], ids["c"])
    assert (by_loner.origin, by_loner.created_by_id, by_loner.created_via_api_key_id) == ("agent", loner_id, loner_key)
    assert (by_loner.created_on_behalf_of_id, by_loner.created_autonomous) == (None, True)


@pytest.mark.parametrize(("given", "other_side"), [s for s in SIDES if s[0] in REVERSED])
async def test_mcp_history_names_a_reversed_relation_from_each_issue_s_side(
    use_test_session, db_session, client, given, other_side
):
    """``follows`` and the other reversed types are stored swapped; each issue's history still reads its own side."""
    world = await build_world(db_session, "LPH")
    alex = UserFactory.build(login="lph_alex", status="active")
    db_session.add(alex)
    await db_session.commit()
    await grant(db_session, alex, world.home, ["view_issues", "manage_issue_relations"])
    a = await issue(db_session, world, world.home, "Harbour survey")
    b = await issue(db_session, world, world.home, "Dock repairs")
    _key_id, raw = await _raw_key(db_session, alex)

    mcp_raw_key_var.set(raw)
    await specivo_add_relation(issue_ref=a.display_key, issue_to_key=b.display_key, relation_type=given)

    client.headers["Authorization"] = f"Bearer {raw}"
    assert await relation_history(client, a) == [(given, b.display_key, None)]
    assert await relation_history(client, b) == [(other_side, a.display_key, None)]
