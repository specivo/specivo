"""Every chat and meeting tool is recognised as one by the rule that hides its steps from outsiders."""

from __future__ import annotations

import re

from specivo.mcp.toolsets import CONVERSATIONS, MEETINGS, TOOLSETS
from specivo.services.audit_hidden_conversations import ABOUT_RE, LIST_TOOLS

#: Always logged with the ref of its chat, which the rule finds under any tool name.
_NAMED_BY_REF = {"ingest_messages"}


def test_every_chat_and_meeting_tool_is_matched() -> None:
    tools = {name.removeprefix("specivo_") for name in (*TOOLSETS[MEETINGS], *TOOLSETS[CONVERSATIONS])}
    assert len(tools) > 10
    missed = {tool for tool in tools if not re.search(ABOUT_RE, tool)}
    assert missed <= _NAMED_BY_REF, f"steps of these tools would show to everybody: {sorted(missed - _NAMED_BY_REF)}"


def test_the_list_tools_exist() -> None:
    known = {name.removeprefix("specivo_") for tools in TOOLSETS.values() for name in tools}
    assert set(LIST_TOOLS) <= known
