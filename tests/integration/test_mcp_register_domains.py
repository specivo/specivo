"""Every ``specivo.mcp.register`` module registers its tools when ``specivo.mcp.server`` is imported.

One real call per domain module goes through the in-process MCP client (the
protocol, the toolset middleware and the tool wrapper), never by calling the
wrapper function directly. Each call must reach the wrapper: it authenticates
exactly once through ``_get_session_and_user`` (except the setup guide, which
opens no session) and ends in a result or a user-facing tool error, never an
unknown-tool or internal error.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client

from specivo.mcp import app as mcp_app
from specivo.mcp import register
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.server import mcp
from specivo.mcp.toolsets import mcp_toolsets_var, parse_toolsets
from tests.integration.test_mcp_transport import mcp_key as mcp_key

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
]

#: One call per register module: (tool, arguments).
CALLS: dict[str, tuple[str, dict[str, Any]]] = {
    "agenda": ("specivo_agenda", {"scope": "project:NOPE"}),
    "agent_sessions": ("specivo_agent_session", {"op": "get"}),
    "ai_spend": ("specivo_ai_spend_budgets", {"op": "list"}),
    "ai_usage": ("specivo_ai_usage", {"op": "list"}),
    "comments": ("specivo_list_comments", {"issue_ref": "NOPE-1"}),
    "guide": ("specivo_setup_guide", {"tool": "specivo_whoami"}),
    "issues": ("specivo_show_issue", {"issue_ref": "NOPE-1"}),
    "knowledge": ("specivo_who_knows", {"project_key": "NOPE", "query": "release notes"}),
    "links": ("specivo_get_links", {"ref": "NOPE-1"}),
    "lookups": ("specivo_whoami", {}),
    "conversations": ("specivo_list_conversations", {"project_key": "NOPE"}),
    "meeting_proposals": ("specivo_meeting_proposals", {"ref": "meeting:NOPE/1", "op": "list"}),
    "meeting_passages": ("specivo_edit_passage", {"ref": "meeting:NOPE/1", "number": 1, "op": "delete"}),
    "meeting_speech": ("specivo_meeting_speech", {"ref": "meeting:NOPE/1"}),
    "meetings": ("specivo_list_meetings", {"project_key": "NOPE"}),
    "metadata": ("specivo_metadata", {"ref": "NOPE-1", "key": "commits", "op": "get"}),
    "notifications": ("specivo_notifications", {"op": "list"}),
    "recurring": ("specivo_list_recurring_patterns", {"project_key": "NOPE"}),
    "relations": ("specivo_list_relations", {"issue_ref": "NOPE-1"}),
    "scheduling": ("specivo_reschedule", {"issue_ref": "NOPE-1"}),
    "search": ("specivo_search", {"query": "release notes"}),
    "sprints": ("specivo_list_sprints", {"project_key": "NOPE"}),
    "tags": ("specivo_list_tags", {"project_key": "NOPE"}),
    "time_tracking": ("specivo_timer", {"op": "get"}),
    "versions": ("specivo_list_versions", {"project_key": "NOPE"}),
    "wiki": ("specivo_list_wiki_pages", {"project_key": "NOPE"}),
}


def test_every_register_module_has_a_call() -> None:
    assert sorted(CALLS) == register.domain_modules()


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.usefixtures("tool_engine")
@pytest.mark.parametrize("domain", sorted(CALLS))
async def test_a_call_reaches_the_registered_wrapper(
    domain: str,
    mcp_key: tuple[str, int, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key, _user_id, _key_id = mcp_key
    real_authenticate = mcp_app.authenticate_mcp_tool
    calls = 0

    async def authenticate(session: Any) -> Any:
        nonlocal calls
        calls += 1
        # The in-memory client has no HTTP layer to stash the key.
        token = mcp_raw_key_var.set(raw_key)
        try:
            return await real_authenticate(session)
        finally:
            mcp_raw_key_var.reset(token)

    monkeypatch.setattr(mcp_app, "authenticate_mcp_tool", authenticate)
    tool, arguments = CALLS[domain]
    toolsets_token = mcp_toolsets_var.set(parse_toolsets("all"))
    try:
        async with Client(mcp) as client:
            result = await client.call_tool(tool, arguments)
    finally:
        mcp_toolsets_var.reset(toolsets_token)

    text = result.content[0].text  # type: ignore[union-attr]
    assert calls == (0 if domain == "guide" else 1), text
    assert "Unknown tool" not in text
    assert "Internal error" not in text
    if result.is_error:
        # The calls name an issue or project that does not exist.
        assert text.startswith(f"Error executing tool {tool}: "), text
        assert text.endswith("not found"), text
