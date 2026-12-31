"""A restricted chat leaks through no MCP tool: the twin of ``test_conversation_leaks.py`` over the agent tools.

Every tool of ``chat_leak_mcp.MCP_READS`` is called as every reader of the world that holds a key: no marker and no ref
outside, the same answer as for a chat that does not exist, and the markers for a member. ``MCP_WRITES`` are refused
outside and change no table, and each works for somebody inside.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.integration.chat_leak_mcp import MCP_READS, MCP_WRITES
from tests.integration.chat_leak_world import READERS, REDACTED, ChatLeakWorld, build_chat_leak_world
from tests.integration.chat_leak_writes import fingerprint
from tests.integration.leak_harness import report
from tests.integration.leak_mcp import McpWrite
from tests.integration.leak_mcp_harness import answer, keyed, read_problems, tool
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

KEYED = keyed(READERS)
CHUNK = 10
#: Who writes in the control, where it is not the account that works for nobody.
INSIDE: dict[str, str] = {}
#: Refused inside too, by another rule: a person decides about a suggestion.
FOR_A_PERSON = frozenset({"accept_suggestion", "reject_suggestion"})


@pytest.fixture
async def chats(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard, steady_readings: None
) -> ChatLeakWorld:
    return await build_chat_leak_world(client, db_session)


@pytest.mark.parametrize("start", range(0, len(MCP_READS), CHUNK))
async def test_no_tool_tells_of_a_restricted_chat(db_session: AsyncSession, chats: ChatLeakWorld, start: int) -> None:
    problems = []
    for entry in MCP_READS[start : start + CHUNK]:
        problems += await read_problems(chats, entry, db_session, KEYED, (REDACTED,))
    assert not problems, report(problems)


@pytest.mark.parametrize("who", ["manager", "agent", "agent_for_manager", "issues_only", "scoped"])
async def test_no_tool_writes_to_a_restricted_chat_from_outside(
    db_session: AsyncSession, chats: ChatLeakWorld, who: str
) -> None:
    [reader] = [r for r in KEYED if r.who == who]
    before = await fingerprint(db_session)
    problems = []
    for entry in MCP_WRITES:
        said, failed = await answer(chats, db_session, reader, tool(entry.tool), entry.args(chats))
        if not failed or "not found" not in said.lower():
            problems.append(f"[{entry.id}] {who}: not refused as not found: {said[:200]!r}")
        # The refusal may repeat the ref the caller gave.
        told = [m for m in (*chats.forbidden, REDACTED) if m in said and m != chats.item_ref]
        problems += [f"[{entry.id}] {who}: {m!r} in the refusal" for m in told]
    after = await fingerprint(db_session)
    problems += [f"{table} changed" for table in before if before[table] != after[table]]
    assert not problems, report(problems)


@pytest.mark.parametrize("entry", MCP_WRITES, ids=lambda entry: entry.id)
async def test_the_same_tools_write_for_a_member(
    db_session: AsyncSession, chats: ChatLeakWorld, entry: McpWrite
) -> None:
    """So that a refusal outside is about the reader and not about the call."""
    [reader] = [r for r in KEYED if r.who == INSIDE.get(entry.id, "autonomous")]
    before = await fingerprint(db_session)
    said, failed = await answer(chats, db_session, reader, tool(entry.tool), entry.args(chats))
    if entry.id in FOR_A_PERSON:
        assert failed and "not found" not in said.lower(), said
        return
    assert not failed, said
    assert before != await fingerprint(db_session)


@pytest.mark.parametrize("op", ["reopen", "link", "dismiss", "assign"])
async def test_a_conflict_of_a_tool_holds_no_words_of_the_chat(
    db_session: AsyncSession, chats: ChatLeakWorld, op: str
) -> None:
    [entry] = [w for w in MCP_WRITES if w.id == op]
    [reader] = [r for r in KEYED if r.who == "autonomous"]
    stale = {**entry.args(chats), "lock_version": 9_999}
    said, failed = await answer(chats, db_session, reader, tool(entry.tool), stale)
    assert failed and "changed" in said, said
    told = (*chats.forbidden, REDACTED, "Can you look at it", "Never mind")
    assert not [m for m in told if m in said], said
