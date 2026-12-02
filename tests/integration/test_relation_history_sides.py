"""Relation history over REST: each issue's entry names the relation from its own side.

A relation given in the "reverse" direction (``follows``, ``blocked``,
``duplicated``, ``copied_from``) is stored the canonical way round, with the
issues swapped. History must still read "A follows B" on A and "B precedes A"
on B, never the inverted type. Read back through the issue API, as a client
sees it. The MCP side is in ``test_mcp_link_provenance.py``.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from tests.factories.user import TEST_PASSWORD, UserFactory
from tests.integration.link_graph_helpers import build_world, grant, issue
from tests.integration.relation_history_helpers import SIDES, relation_history

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _signed_in_client(client: AsyncClient, user: User) -> AsyncClient:
    resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
    return client


@pytest.mark.parametrize(("given", "other_side"), SIDES)
async def test_each_issue_s_history_names_the_relation_from_its_own_side(
    client: AsyncClient, db_session: AsyncSession, given: str, other_side: str
) -> None:
    world = await build_world(db_session, "RHS")
    alex = UserFactory.build(login="rhs_alex", status="active")
    db_session.add(alex)
    await db_session.commit()
    await grant(db_session, alex, world.home, ["view_issues", "manage_issue_relations", "edit_issues"])
    a = await issue(db_session, world, world.home, "Harbour survey")
    b = await issue(db_session, world, world.home, "Dock repairs")
    await _signed_in_client(client, alex)

    resp = await client.post(
        f"/api/v1/issues/{a.display_key}/relations/",
        json={"issue_to_key": b.display_key, "relation_type": given},
    )
    assert resp.status_code == 201, resp.text
    assert await relation_history(client, a) == [(given, b.display_key, None)]
    assert await relation_history(client, b) == [(other_side, a.display_key, None)]

    # Removing it reads the same way round.
    resp = await client.delete(f"/api/v1/relations/{resp.json()['id']}/")
    assert resp.status_code == 204, resp.text
    assert (await relation_history(client, a))[-1] == (given, None, b.display_key)
    assert (await relation_history(client, b))[-1] == (other_side, None, a.display_key)
