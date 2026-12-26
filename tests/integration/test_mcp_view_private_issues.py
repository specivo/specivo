"""The MCP issue reads follow ``view_private_issues``: the world of ``test_view_private_issues``.

Each tool is called through the server's entry point with the reader's key,
so the key is authenticated and an agent bound to its person as for a real
client.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_list_issues, specivo_show_issue
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.integration.test_view_private_issues import build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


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


@pytest.mark.parametrize(
    ("reader", "sees"),
    [("holder", True), ("agent_for_holder", True), ("plain", False), ("own_holder", False), ("agent_for_plain", False)],
)
async def test_list_and_show(use_test_session, db_session: AsyncSession, reader: str, sees: bool) -> None:
    clear_role_cache(db_session)
    w = await build_world(db_session)
    # Plain values: a tool call may expire the ORM rows.
    project_key, pub_key, priv_key = w.project.key, w.pub.display_key, w.priv.display_key
    raw = w.keys.get(reader)
    if raw is None:
        _row, raw = await ApiKeyService().create_key(db_session, w.users[reader].id, f"vpi-mcp-{reader}")
        await db_session.commit()
    mcp_raw_key_var.set(raw)

    listed = await specivo_list_issues(project_key=project_key, status="all")
    assert (pub_key in listed) is (reader != "own_holder")
    assert (priv_key in listed) is sees
    if sees:
        assert "Quiet harbour" in await specivo_show_issue(issue_ref=priv_key)
    else:
        with pytest.raises(ToolError):
            await specivo_show_issue(issue_ref=priv_key)
    clear_role_cache(db_session)
