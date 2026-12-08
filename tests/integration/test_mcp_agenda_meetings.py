"""MCP ``specivo_agenda`` with meetings: one meeting in Bangkok read by a Bangkok and a UTC participant.

The text lines give the start and end in the caller's zone and the zone;
the UTC reader also gets the meeting's own Bangkok times. Serial: the MCP
tools share process-global state.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.agenda import specivo_agenda
from tests.integration.meeting_calendar_world import build_calendar_meetings_world, frozen_clock, meeting  # noqa: F401
from tests.integration.meeting_world import World

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine"),
]


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest.fixture
async def world(db_session: AsyncSession, use_test_session: None, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MCM")


async def test_meeting_lines_for_a_bangkok_and_a_utc_participant(client: AsyncClient, world: World) -> None:
    both = [{"user_id": world.user("participant").id}, {"user_id": world.user("member").id}]
    made = await meeting(client, world, participants=both)
    early = await meeting(
        client,
        world,
        title="Early review",
        starts_at="2026-12-04T06:30:00",
        ends_at="2026-12-04T07:00:00",
        participants=both,
    )

    mcp_raw_key_var.set(world.keys["participant"])
    lines = (await specivo_agenda(since="2026-12-01", until="2026-12-07", kinds=["meeting"])).splitlines()
    assert lines[0].startswith("Agenda (me) 2026-12-01..2026-12-07, Asia/Bangkok, "), lines
    day = lines.index("2026-12-03 Thu")
    assert lines[day + 1] == f"  10:00-10:45 {made['ref']} Weekly sync (Asia/Bangkok)"
    day = lines.index("2026-12-04 Fri")
    assert lines[day + 1] == f"  06:30-07:00 {early['ref']} Early review (Asia/Bangkok)"

    mcp_raw_key_var.set(world.keys["member"])
    lines = (await specivo_agenda(since="2026-12-01", until="2026-12-07", kinds=["meeting"])).splitlines()
    assert lines[0].startswith("Agenda (me) 2026-12-01..2026-12-07, UTC, ")
    day = lines.index("2026-12-03 Thu")
    # Both on 3 December in UTC: the early review starts at 23:30 the day before Bangkok's 4 December.
    assert lines[day + 1 : day + 3] == [
        f"  03:00-03:45 {made['ref']} Weekly sync (UTC; 10:00-10:45 Asia/Bangkok)",
        f"  23:30-00:00 {early['ref']} Early review (UTC; 06:30-07:00 Asia/Bangkok)",
    ]
    assert "2026-12-04 Fri" not in lines

    data = json.loads(await specivo_agenda(since="2026-12-01", until="2026-12-07", kinds=["meeting"], format="json"))
    assert [(item["ref"], item["date"], item["timezone"]) for item in data["items"]] == [
        (made["ref"], "2026-12-03", "Asia/Bangkok"),
        (early["ref"], "2026-12-03", "Asia/Bangkok"),
    ]
