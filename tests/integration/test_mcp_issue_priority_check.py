"""MCP issue tools: an unknown or inactive priority is a clear refusal naming the priority, not a database error.

``specivo_create_issue`` and ``specivo_update_issue`` run on the server's own
entry point with a member's API key. Serial: the MCP tools share
process-global state.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_update_issue
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from tests.factories.lookups import PriorityFactory
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_UNKNOWN = 987_654_321


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every MCP tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest.fixture
async def setup(db_session: AsyncSession, use_test_session: None) -> tuple[World, User, int]:
    world = await build_world(db_session, "MPC")
    alex = UserFactory.build(login="mpc_alex", status="active")
    retired = PriorityFactory.build(name="MPC Retired", position=9, active=False)
    db_session.add_all([alex, retired])
    await db_session.commit()
    await grant(db_session, alex, world.home, ["view_issues", "add_issues", "edit_issues"])
    _key, raw = await ApiKeyService().create_key(db_session, user_id=alex.id, name="mpc-alex-key")
    await db_session.commit()
    mcp_raw_key_var.set(raw)
    return world, alex, int(retired.id)


@pytest.mark.parametrize("which", ["unknown", "inactive"])
async def test_create_issue_refuses_an_unknown_or_inactive_priority(setup, which: str) -> None:
    world, _alex, retired = setup
    priority_id = _UNKNOWN if which == "unknown" else retired
    with pytest.raises(ToolError, match="(?i)priority"):
        await specivo_create_issue(
            project_key=world.home.key, tracker_id=world.tracker_id, subject="Water the plants", priority_id=priority_id
        )


@pytest.mark.parametrize("which", ["unknown", "inactive"])
async def test_update_issue_refuses_an_unknown_or_inactive_priority(setup, which: str) -> None:
    world, _alex, retired = setup
    created = await specivo_create_issue(project_key=world.home.key, tracker_id=world.tracker_id, subject="Sweep")
    key = created.split()[2].rstrip(":")
    priority_id = _UNKNOWN if which == "unknown" else retired
    with pytest.raises(ToolError, match="(?i)priority"):
        await specivo_update_issue(issue_ref=key, priority_id=priority_id)
