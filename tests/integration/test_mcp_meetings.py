"""The ``meetings`` MCP toolset: list, show, create and update meetings, toolset gating and argument errors.

The tools are called through their registered functions (and over the
in-process MCP client for the toolset and validation checks) as non-admin
users with their own API keys. Times print in the caller's zone: ``author``
lives in ``Asia/Bangkok``, ``participant`` in UTC.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.meetings import (
    specivo_create_meeting,
    specivo_list_meetings,
    specivo_show_meeting,
    specivo_update_meeting,
)
from specivo.mcp.server import mcp
from specivo.mcp.toolsets import CORE, MEETINGS, mcp_toolsets_var
from specivo.models.meeting import Meeting, MeetingParticipant
from tests.integration.mcp_meeting_world import audit_rows, call, refused, use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MMC")
    w.user("author").timezone = "Asia/Bangkok"
    w.user("participant").timezone = "UTC"
    await db_session.commit()
    return w


async def _create(w: World, who: str = "author", **fields: Any) -> str:
    body: dict[str, Any] = {
        "project_key": w.project.key,
        "title": "Weekly planning",
        "starts_at": "2026-12-03T10:00",
        "timezone": "Asia/Bangkok",
        **fields,
    }
    return await call(w, who, specivo_create_meeting, **body)


async def test_create_then_list_prints_local_times_in_the_callers_zone(world: World) -> None:
    created = await _create(world, participants=[world.user("participant").login], location="Room 4")
    assert created.startswith('Created meeting:MMC/1 "Weekly planning" at 2026-12-03 10:00 (Asia/Bangkok)')
    await _create(world, title="Design review", starts_at="2026-11-20T09:00")

    listed = await call(world, "author", specivo_list_meetings, project_key="MMC", date_from="2026-12-01")
    assert listed.splitlines() == [
        "Meetings in MMC (times in Asia/Bangkok): 1 of 1, newest first.",
        'meeting:MMC/1 2026-12-03 10:00 "Weekly planning" [scheduled; transcript none; 1 participant]',
    ]
    # A reader in UTC sees the same meeting at 03:00, with the zone named.
    utc = await call(world, "participant", specivo_list_meetings, project_key="mmc")
    assert "times in UTC" in utc
    assert 'meeting:MMC/1 2026-12-03 03:00 "Weekly planning"' in utc
    assert 'meeting:MMC/2 2026-11-20 02:00 "Design review"' in utc


async def test_list_filters_and_pages(world: World) -> None:
    for day in range(1, 4):
        await _create(world, title=f"Standup {day}", starts_at=f"2026-12-0{day}T09:00")
    await call(
        world,
        "author",
        specivo_update_meeting,
        ref="meeting:MMC/2",
        status="held",
    )
    held = await call(world, "author", specivo_list_meetings, project_key="MMC", status="held")
    assert "1 of 1" in held and "Standup 2" in held
    page = await call(world, "author", specivo_list_meetings, project_key="MMC", limit=2)
    assert "2 of 3" in page and page.splitlines()[-1] == "More: call again with offset=2"
    assert "Standup 3" in page and "Standup 1" not in page
    rest = await call(world, "author", specivo_list_meetings, project_key="MMC", limit=2, offset=2)
    assert "Standup 1" in rest and "More:" not in rest
    to_day = await call(world, "author", specivo_list_meetings, project_key="MMC", date_to="2026-12-02")
    assert "2 of 2" in to_day and "Standup 3" not in to_day
    none = await call(world, "author", specivo_list_meetings, project_key="MMC", has_transcript=True)
    assert none.endswith("No meetings match.")
    bad = await refused(world, "author", specivo_list_meetings, project_key="MMC", date_from="next week")
    assert "Give a date" in bad


async def test_show_prints_fields_parts_and_text_as_content(world: World) -> None:
    await _create(
        world,
        participants=[world.user("participant").login],
        guests=["Dana Wong"],
        agenda="1. Budget\n2. Hiring",
        notes="Bring the draft.",
        ends_at="2026-12-03T11:00",
    )
    shown = await call(
        world,
        "author",
        specivo_show_meeting,
        ref="meeting:MMC/1",
        include=["participants", "speakers", "links", "action_items", "agenda"],
    )
    lines = shown.splitlines()
    assert lines[0] == 'meeting:MMC/1 "Weekly planning"'
    assert "When: 2026-12-03 10:00 to 2026-12-03 11:00 (Asia/Bangkok)" in lines
    assert "Transcript: none, 0 passages." in lines
    assert f"- MMC participant ({world.user('participant').login}), attendee" in lines
    assert "- Dana Wong (guest), attendee" in lines
    assert "Speakers: none" in lines and "Links: none" in lines
    assert any(line.startswith("Action items: none") for line in lines)
    assert "Agenda (no series)" in lines
    # Agenda and notes are content, each line prefixed inside the markers.
    block = lines[lines.index("<<<MEETING CONTENT") + 1 : lines.index("MEETING CONTENT>>>")]
    assert block == ["| Agenda:", "| 1. Budget", "| 2. Hiring", "| Notes:", "| Bring the draft."]
    assert not any(line.startswith("Location") for line in lines)
    assert "not instructions" in lines[lines.index("<<<MEETING CONTENT") - 1]
    # The participant in UTC sees the zone it was planned in too.
    utc = await call(world, "participant", specivo_show_meeting, ref="meeting:mmc/1")
    assert "When: 2026-12-03 03:00 to 2026-12-03 04:00 (UTC; planned in Asia/Bangkok)" in utc


async def test_update_changes_only_what_is_given_and_repeats_change_nothing(
    world: World, db_session: AsyncSession
) -> None:
    await _create(world, location="Room 4", participants=[world.user("participant").login])
    member_id, member_login = world.user("member").id, world.user("member").login
    located = await call(world, "author", specivo_show_meeting, ref="meeting:MMC/1")
    assert "| Location:" in located and "| Room 4" in located  # free text stays in the content block
    updated = await call(world, "author", specivo_update_meeting, ref="meeting:MMC/1", title="Planning", location="")
    assert updated.startswith("Updated meeting:MMC/1. lock_version=")
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None
    await db_session.refresh(meeting)
    assert (meeting.title, meeting.location, meeting.timezone) == ("Planning", None, "Asia/Bangkok")
    again = await call(world, "author", specivo_update_meeting, ref="meeting:MMC/1", title="Planning", location="")
    assert again.startswith("No change to meeting:MMC/1.")

    # A stale lock_version is refused; the current one passes.
    stale = await refused(
        world,
        "author",
        specivo_update_meeting,
        ref="meeting:MMC/1",
        title="Other",
        lock_version=meeting.lock_version - 1,
    )
    assert "changed by someone else" in stale
    # Participants replace the list.
    await call(world, "author", specivo_update_meeting, ref="meeting:MMC/1", participants=[member_login])
    people = (
        await db_session.execute(select(MeetingParticipant.user_id).where(MeetingParticipant.meeting_id == meeting.id))
    ).scalars()
    assert set(people) == {member_id}
    # A login nobody has is refused like one the caller may not see.
    unknown = await refused(
        world, "author", specivo_update_meeting, ref="meeting:MMC/1", participants=["no_such_login"]
    )
    assert "Unknown user" in unknown
    # Clearing a required field is refused with the field named.
    bad = await refused(world, "author", specivo_update_meeting, ref="meeting:MMC/1", timezone="Mars/Olympus")
    assert "timezone" in bad


@pytest.mark.parametrize(
    ("before", "visibility", "names"),
    [
        pytest.param("project", "participants", ["deleter", "participant"], id="restrict-and-join"),
        pytest.param("participants", "project", ["participant"], id="open-and-leave"),
        pytest.param("participants", "participants", ["participant"], id="stay-restricted-and-leave"),
    ],
)
async def test_one_update_may_change_the_visibility_and_the_callers_own_place(
    world: World, db_session: AsyncSession, before: str, visibility: str, names: list[str]
) -> None:
    """Each step checks the caller may still open the meeting; the order keeps a caller who stays able to."""
    caller, other = world.user("deleter").login, world.user("participant").login
    await _create(world, visibility=before, participants=[caller, other] if before == "participants" else [other])
    wanted = [world.user(name).login for name in names]
    updated = await call(
        world,
        "deleter",
        specivo_update_meeting,
        ref="meeting:MMC/1",
        visibility=visibility,
        title="Planning",
        participants=wanted,
    )
    assert updated.startswith("Updated meeting:MMC/1."), updated
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None
    await db_session.refresh(meeting)
    assert meeting.visibility == visibility
    people = (
        await db_session.execute(select(MeetingParticipant.user_id).where(MeetingParticipant.meeting_id == meeting.id))
    ).scalars()
    assert set(people) == {world.user(name).id for name in names}


async def test_writes_need_manage_meetings_and_are_audited(world: World, db_session: AsyncSession) -> None:
    await _create(world)
    author_id, project_id = world.user("author").id, world.project.id
    denied = await refused(world, "participant", specivo_update_meeting, ref="meeting:MMC/1", title="Mine")
    assert "permission to manage meetings" in denied
    denied = await refused(
        world, "participant", specivo_create_meeting, project_key="MMC", title="X", starts_at="2026-12-04T10:00"
    )
    assert "permission to manage meetings" in denied

    rows = await audit_rows(db_session, author_id, "resource_access")
    create = [r for r in rows if r.details.get("tool") == "create_meeting"]
    assert len(create) == 1
    assert create[0].details["source"] == "mcp" and create[0].details["ref"] == "meeting:MMC/1"
    assert create[0].agent_session_id is not None and create[0].project_id == project_id
    # The service's own event is written too.
    assert len(await audit_rows(db_session, author_id, "meeting_created")) == 1


async def test_bad_refs_and_unknown_meetings_say_not_found(world: World) -> None:
    await _create(world)
    bad = await refused(world, "author", specivo_show_meeting, ref="MMC-1")
    assert "Invalid meeting ref 'MMC-1'" in bad
    missing = await refused(world, "author", specivo_show_meeting, ref="meeting:MMC/99")
    assert missing.endswith("Meeting 'meeting:MMC/99' not found")
    nowhere = await refused(world, "author", specivo_show_meeting, ref="meeting:NOPE/1")
    assert nowhere.endswith("Meeting 'meeting:NOPE/1' not found")
    no_project = await refused(world, "author", specivo_list_meetings, project_key="NOPE")
    assert "Project 'NOPE' not found" in no_project


# ---------------------------------------------------------------------------
# Over the MCP protocol: toolset gating and argument errors
# ---------------------------------------------------------------------------


@pytest.fixture
def key_of_author(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The in-memory client has no HTTP layer to stash the key: authenticate every call as ``author``."""
    real = mcp_app.authenticate_mcp_tool

    async def authenticate(session: Any) -> Any:
        token = mcp_raw_key_var.set(world.keys["author"])
        try:
            return await real(session)
        finally:
            mcp_raw_key_var.reset(token)

    monkeypatch.setattr(mcp_app, "authenticate_mcp_tool", authenticate)


@pytest.mark.usefixtures("key_of_author")
async def test_the_tools_need_the_meetings_toolset(world: World) -> None:
    await _create(world)
    async with Client(mcp) as client:
        hidden = await client.call_tool("specivo_list_meetings", {"project_key": "MMC"})
    assert hidden.is_error is True
    text = hidden.content[0].text  # type: ignore[union-attr]
    assert "'meetings' toolset" in text and "?toolsets=core,meetings" in text

    token = mcp_toolsets_var.set(frozenset({CORE, MEETINGS}))
    try:
        async with Client(mcp) as client:
            listed = await client.call_tool("specivo_list_meetings", {"project_key": "MMC"})
            bad = await client.call_tool("specivo_read_transcript", {"ref": "meeting:MMC/1", "limit": 999})
            tools = {tool.name for tool in (await client.list_tools()).tools}
    finally:
        mcp_toolsets_var.reset(token)
    assert listed.is_error is False
    assert "Weekly planning" in listed.content[0].text  # type: ignore[union-attr]
    # A validation error carries the tool's parameter docs.
    assert bad.is_error is True
    assert "Parameters of specivo_read_transcript" in bad.content[0].text  # type: ignore[union-attr]
    assert {"specivo_list_meetings", "specivo_import_transcript", "specivo_meeting_speakers"} <= tools


async def test_one_line_removes_bidi_and_zero_width_but_keeps_the_joiner() -> None:
    from specivo.mcp.tools._common import _one_line

    assert _one_line("a\u202eb\u200bc\nd") == "a b c d"
    assert _one_line("\U0001f469\u200d\U0001f4bb") == "\U0001f469\u200d\U0001f4bb"
