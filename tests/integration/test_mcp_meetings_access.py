"""Who reaches a meeting through the ``meetings`` MCP tools, and what an agent's refused write leaves behind.

The cast (``tests/integration/meeting_world.py``), all non-admin, on a
restricted meeting whose title is :data:`SECRET` and whose transcript holds
:data:`PHRASE`:

- ``participant`` takes part and reads it (the paired "sees something");
- ``member`` reads meetings in the project but does not take part;
- ``outsider`` has no membership; ``scoped`` holds a key limited to the
  other project;
- ``agent`` is a service account that takes part itself and works for
  ``member``: every tool answers "not found", and a write also writes one
  throttled ``on_behalf_of_refused`` row after the answer;
- ``agent_for_deleter`` takes part and works for ``deleter``, who takes
  part: it reads and writes, and its rows name the person;
- ``autonomous``: a participant service account working for nobody, bound
  by its own rights only.

Every refusal is checked for the absence of the title and the passage text in
its message; list answers are checked for the absence of the line and for a
lower count than the participant's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import audit_hold
from specivo.mcp.audit_hold import drain
from specivo.mcp.register.meetings import (
    specivo_create_meeting,
    specivo_import_transcript,
    specivo_list_meetings,
    specivo_meeting_speakers,
    specivo_read_transcript,
    specivo_show_meeting,
    specivo_update_meeting,
)
from specivo.models.meeting import Meeting
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    content_lines,
    refused,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, build_world, forget_audit_throttle, join

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

SECRET = "Quarterly merger briefing"
PHRASE = "Saffron lighthouse protocol"
REF = "meeting:MMA/2"
TRANSCRIPT = f"Nok Sriwan: The {PHRASE} starts on Monday.\nAlex Kim: Agreed.\n"
#: The participants of the restricted meeting (``member`` and ``outsider`` are not).
TAKING_PART = ("participant", "deleter", "agent", "agent_for_deleter", "autonomous")

Tool = Callable[..., Awaitable[str]]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MMA")
    autonomous = ServiceAccountFactory.build(login="mma_autonomous", display_name="MMA autonomous", status="active")
    db_session.add(autonomous)
    await db_session.flush()
    editor = (await db_session.execute(select(Role).where(Role.name == "MMA Editor"))).scalar_one()
    await join(db_session, autonomous, w.project, editor)
    _key, raw = await ApiKeyService().create_key(db_session, autonomous.id, "mma-autonomous", check_scope_access=False)
    w.users["autonomous"] = autonomous
    w.keys["autonomous"] = raw
    await db_session.commit()
    clear_role_cache(db_session)
    # An open meeting first, so the restricted one is number 2.
    await call(
        w, "author", specivo_create_meeting, project_key="MMA", title="Open standup", starts_at="2026-12-02T09:00"
    )
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MMA",
        title=SECRET,
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
        visibility="participants",
        participants=[w.user(name).login for name in TAKING_PART],
    )
    await call(w, "author", specivo_import_transcript, ref=REF, content=TRANSCRIPT, dry_run=False)
    return w


def _reads() -> list[tuple[Tool, dict[str, Any]]]:
    return [
        (specivo_show_meeting, {"ref": REF, "include": ["participants", "speakers", "links", "agenda"]}),
        (specivo_read_transcript, {"ref": REF}),
        (specivo_read_transcript, {"ref": f"{REF}#p1"}),
        (specivo_meeting_speakers, {"ref": REF}),
    ]


def _writes() -> list[tuple[Tool, dict[str, Any]]]:
    return [
        (specivo_update_meeting, {"ref": REF, "notes": "Changed by someone"}),
        (specivo_import_transcript, {"ref": REF, "content": TRANSCRIPT}),
        (specivo_import_transcript, {"ref": REF, "content": TRANSCRIPT, "dry_run": False, "mode": "append"}),
        (specivo_meeting_speakers, {"ref": REF, "op": "map", "label": "Alex Kim", "nobody": True}),
    ]


def _hidden(text: str) -> None:
    assert SECRET not in text and PHRASE not in text, text


async def _list_count(w: World, who: str) -> tuple[str, int]:
    listed = await call(w, who, specivo_list_meetings, project_key="MMA")
    return listed, int(listed.splitlines()[0].split(": ")[1].split(" of ")[1].split(",")[0])


async def test_a_participant_reads_everything(world: World) -> None:
    listed, count = await _list_count(world, "participant")
    assert count == 2 and f'{REF} 2026-12-03 03:00 "{SECRET}"' in listed
    for tool, kwargs in _reads():
        assert "MMA" in await call(world, "participant", tool, **kwargs)
    page = await call(world, "participant", specivo_read_transcript, ref=REF)
    assert any(PHRASE in line for line in content_lines(page))


@pytest.mark.parametrize("who", ["member", "agent"])
async def test_a_non_participant_and_an_agent_for_one_find_nothing(world: World, who: str) -> None:
    listed, count = await _list_count(world, who)
    _hidden(listed)
    assert count == 1 and REF not in listed
    _, participant_count = await _list_count(world, "participant")
    assert participant_count > count
    for tool, kwargs in [*_reads(), *_writes()]:
        message = await refused(world, who, tool, **kwargs)
        _hidden(message)
        assert message.endswith(f"Meeting '{kwargs['ref']}' not found"), message


@pytest.mark.parametrize("who", ["outsider", "scoped"])
async def test_no_membership_or_a_key_for_another_project_reaches_nothing(world: World, who: str) -> None:
    listing = await refused(world, who, specivo_list_meetings, project_key="MMA")
    assert "Project 'MMA' not found" in listing
    _hidden(listing)
    for tool, kwargs in [*_reads(), *_writes()]:
        message = await refused(world, who, tool, **kwargs)
        _hidden(message)
        assert "not found" in message
    # The open meeting is out of reach too.
    assert "not found" in await refused(world, who, specivo_show_meeting, ref="meeting:MMA/1")


async def test_an_agent_refused_for_its_person_writes_one_held_refusal_per_write(
    world: World, db_session: AsyncSession
) -> None:
    agent_id, member_id, project_id = world.user("agent").id, world.user("member").id, world.project.id
    for tool, kwargs in _writes():
        await drain()  # the previous call's held row is decided first, then its window forgotten
        await forget_audit_throttle()
        _hidden(await refused(world, "agent", tool, **kwargs))
    rows = await audit_rows(db_session, agent_id, "on_behalf_of_refused")
    assert len(rows) == len(_writes())
    for row in rows:
        assert row.details["reason"] == "on_behalf_of_not_permitted"
        assert row.details["on_behalf_of"] == member_id
        assert row.project_id == project_id
        assert row.resource_id is None and SECRET not in str(row.details)
    # Nothing was changed, and no read refusal was audited.
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == project_id, Meeting.number == 2))
    assert meeting is not None and meeting.notes is None
    for tool, kwargs in _reads():
        await drain()
        await forget_audit_throttle()
        await refused(world, "agent", tool, **kwargs)
    assert len(await audit_rows(db_session, agent_id, "on_behalf_of_refused")) == len(_writes())


async def test_an_agent_whose_person_takes_part_reads_and_writes_for_them(
    world: World, db_session: AsyncSession
) -> None:
    agent_id, deleter_id = world.user("agent_for_deleter").id, world.user("deleter").id
    participant_login, agent_login = world.user("participant").login, world.user("agent_for_deleter").login
    assert PHRASE in await call(world, "agent_for_deleter", specivo_read_transcript, ref=REF)
    updated = await call(world, "agent_for_deleter", specivo_update_meeting, ref=REF, notes="Agreed: Monday")
    assert updated.startswith(f"Updated {REF}.")
    rows = [r for r in await audit_rows(db_session, agent_id, "resource_access") if r.details.get("op") == "update"]
    assert len(rows) == 1
    row = rows[0]
    assert row.details["source"] == "mcp" and row.details["tool"] == "update_meeting"
    assert row.details["on_behalf_of"] == deleter_id
    assert row.agent_session_id is not None
    assert len(await audit_rows(db_session, agent_id, "on_behalf_of_refused")) == 0
    # An agent cannot leave its person unable to open the meeting.
    dropped = await refused(
        world,
        "agent_for_deleter",
        specivo_update_meeting,
        ref=REF,
        participants=[participant_login, agent_login],
    )
    assert "may not make this change" in dropped


async def test_an_autonomous_agent_follows_its_own_rights(world: World, db_session: AsyncSession) -> None:
    page = await call(world, "autonomous", specivo_read_transcript, ref=REF)
    assert any(PHRASE in line for line in content_lines(page))
    await call(world, "autonomous", specivo_update_meeting, ref=REF, location="Room 2")
    rows = [
        r
        for r in await audit_rows(db_session, world.user("autonomous").id, "resource_access")
        if r.details.get("op") == "update"
    ]
    assert len(rows) == 1 and rows[0].details.get("autonomous") is True


async def test_the_refusal_row_is_written_only_after_the_call_answered(world: World, db_session: AsyncSession) -> None:
    """The row is held while the call runs (no timing oracle) and written by the task that follows it."""
    agent_id = world.user("agent").id
    await drain()
    await forget_audit_throttle()
    pause = asyncio.Event()
    real = audit_hold._decide_and_write

    async def after_the_answer(*args: Any) -> None:
        await pause.wait()
        await real(*args)

    audit_hold._decide_and_write = after_the_answer  # type: ignore[assignment]
    try:
        _hidden(await refused(world, "agent", specivo_update_meeting, ref=REF, notes="Held"))
        held = await db_session.scalar(
            select(func.count())
            .select_from(SecurityAuditLog)
            .where(SecurityAuditLog.user_id == agent_id, SecurityAuditLog.event_type == "on_behalf_of_refused")
        )
        assert held == 0
        pause.set()
        await drain()
    finally:
        audit_hold._decide_and_write = real  # type: ignore[assignment]
    assert len(await audit_rows(db_session, agent_id, "on_behalf_of_refused")) == 1
