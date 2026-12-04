"""Workflow rules of an agent acting for a person, over MCP (world: ``on_behalf_workflow_world``).

``specivo_update_issue`` reaches the same check as REST: ``for_rita`` (a
``Manager`` agent working for a ``Reporter``) may not close the seed or change
its read-only version, and nothing is stored; ``for_mona`` and ``loner`` may.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_update_issue
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_workflow_world import (
    REFUSED,
    WorkflowWorld,
    build_workflow_world,
    refusals,
    stored_seed,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> WorkflowWorld:
    return await build_workflow_world(db_session, "OBX")


async def _update(w: WorkflowWorld, who: str, **changes: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await specivo_update_issue(issue_ref=w.seed_key, **changes)
    finally:
        mcp_raw_key_var.reset(token)


async def test_a_change_the_persons_workflow_forbids_is_a_tool_error(
    db_session: AsyncSession, world: WorkflowWorld
) -> None:
    w = world
    open_id, closed_id, first_id, second_id = w.open.id, w.closed.id, w.first.id, w.second.id
    agent_id = w.user("for_rita").id
    for changes in ({"status_id": closed_id}, {"fixed_version_id": second_id}):
        with pytest.raises(ToolError) as exc:
            await _update(w, "for_rita", **changes)
        message = str(exc.value)
        assert "may not make this change" in message, message
        assert "allowed" not in message.lower(), message
    seed = await stored_seed(db_session, w)
    assert (seed.status_id, seed.fixed_version_id) == (open_id, first_id)
    rows = await refusals(db_session, agent_id)
    assert rows and {r.details["reason"] for r in rows} == {REFUSED}


@pytest.mark.parametrize("who", ["for_mona", "loner"])
async def test_an_agent_whose_person_may_closes_and_retargets(
    db_session: AsyncSession, world: WorkflowWorld, who: str
) -> None:
    w = world
    closed_id, second_id = w.closed.id, w.second.id
    out = await _update(w, who, status_id=closed_id, fixed_version_id=second_id)
    assert "Updated issue" in out, out
    seed = await stored_seed(db_session, w)
    assert (seed.status_id, seed.fixed_version_id) == (closed_id, second_id)
