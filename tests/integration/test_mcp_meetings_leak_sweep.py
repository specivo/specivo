"""The leak sweep and the on-behalf-of sweep over every MCP tool that reads or writes meeting content.

Same canary world and readers as ``test_meetings_leak_sweep.py``; each tool of ``leak_mcp.MCP_READS`` is called as
every reader that holds an API key (a person's own key, a service account, a project-limited key). A reader who
may not open the meeting gets no canary string and no meeting ref in the answer or the error; a reader who may
gets what the entry says it shows. ``MCP_WRITES`` run as the participant account working for a non-participant
(refused as not found, nothing written) and as the one working for a participant (writes, on behalf of the person).
Serial: the tools run on the process-global engine and MCP session state.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import server
from specivo.mcp.auth import mcp_raw_key_var
from tests.integration.leak_mcp import MCP_READS, MCP_RESOURCES, MCP_WRITES, McpResource, McpWrite
from tests.integration.leak_mcp_harness import answer, keyed, read_problems, tool
from tests.integration.leak_world import (
    READERS,
    REDACTED,
    CanaryWorld,
)
from tests.integration.leak_writes import fingerprint
from tests.integration.mcp_meeting_world import call, use_test_session  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

#: Readers that can call a tool: they hold an API key (anonymous visitors have none).
KEYED = keyed(READERS)


async def test_no_mcp_read_tool_leaks_the_restricted_meeting(db_session: AsyncSession, canary: CanaryWorld) -> None:
    problems: list[str] = []
    for entry in MCP_READS:
        problems += await read_problems(canary, entry, db_session, KEYED, (REDACTED,))
    assert not problems, f"{len(problems)} problems:\n" + "\n".join(problems)


async def _read_resource(cw: CanaryWorld, who: str, entry: McpResource) -> str:
    """What *who* reads from a resource, a template or a prompt (as the text of every part)."""
    token = mcp_raw_key_var.set(cw.world.keys[who])
    try:
        if entry.kind == "prompt":
            result = await server.mcp.get_prompt(entry.id, entry.arguments)
            return str(result)
        parts = await server.mcp.read_resource(entry.uri)
        return "".join(str(part.content) for part in parts)  # type: ignore[union-attr]
    finally:
        mcp_raw_key_var.reset(token)


async def test_no_mcp_resource_or_prompt_leaks_the_restricted_meeting(canary: CanaryWorld) -> None:
    """Every resource, template and prompt, read as every reader with a key.

    Today they are static docs, so this guards the registry (``test_leak_registry``) more than it finds a leak:
    a resource that reads project data later is swept from its first day.
    """
    problems: list[str] = []
    for entry in MCP_RESOURCES:
        for reader in KEYED:
            text = await _read_resource(canary, reader.who or "", entry)
            where = f"[{entry.id}] {reader.name}"
            problems += [f"{where}: {s!r} in the answer" for s in (*canary.forbidden, REDACTED) if s in text]
            if entry.shows not in text:
                problems.append(f"{where}: {entry.shows!r} missing (positive control)")
    assert not problems, "\n".join(problems)


async def test_a_meetings_list_over_mcp_counts_two_fewer_for_a_reader_who_may_not_open_them(
    canary: CanaryWorld,
) -> None:
    """The count line of the list differs by exactly the restricted meetings; the participant's is the control."""
    fn = tool("specivo_list_meetings")

    async def total(who: str) -> int:
        text = await call(canary.world, who, fn, project_key=canary.key)
        return int(text.splitlines()[0].split(": ")[1].split(" of ")[1].split(",")[0])

    allowed = await total("participant")
    assert allowed >= 3
    for who in ("manager", "member", "agent", "agent_for_author"):
        assert await total(who) == allowed - 2, who


async def _write_problems(cw: CanaryWorld, db: AsyncSession, who: str, entries: tuple[McpWrite, ...]) -> list[str]:
    problems: list[str] = []
    for entry in entries:
        before = await fingerprint(db, cw)
        text, failed = await answer(cw, db, next(r for r in READERS if r.who == who), tool(entry.tool), entry.args(cw))
        after = await fingerprint(db, cw)
        where = f"[{entry.id}] {who}"
        if who == "agent":
            if not failed:
                problems.append(f"{where}: not refused: {text[:200]}")
            if before != after:
                problems.append(f"{where}: refused but the tables changed")
            if entry.refusal and entry.refusal not in text:
                problems.append(f"{where}: expected {entry.refusal!r}, got {text[:200]!r}")
            # The refusal names the meeting the caller named; nothing else of it.
            leaked = [s for s in (*cw.forbidden, REDACTED) if s in text and s != cw.meeting_ref]
            problems += [f"{where}: {s!r} in the refusal" for s in leaked]
        elif entry.allowed_refused:
            if not failed:
                problems.append(f"{where}: expected a refusal, got {text[:200]!r}")
        elif failed:
            problems.append(f"{where}: refused: {text[:300]}")
        elif before == after and entry.id not in ("dismiss_finding",):
            problems.append(f"{where}: succeeded but nothing changed")
    return problems


async def test_an_mcp_write_for_a_person_who_may_not_open_the_meeting_is_refused_and_writes_nothing(
    db_session: AsyncSession, canary: CanaryWorld
) -> None:
    problems = await _write_problems(canary, db_session, "agent", MCP_WRITES)
    assert not problems, "\n".join(problems)


async def test_an_mcp_write_for_a_participant_succeeds(db_session: AsyncSession, canary: CanaryWorld) -> None:
    problems = await _write_problems(canary, db_session, "agent_for_deleter", MCP_WRITES)
    assert not problems, "\n".join(problems)
