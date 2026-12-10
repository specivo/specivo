"""Who may correct and link a restricted meeting's passages over MCP, and what a refused or allowed write leaves behind.

The cast (``tests/integration/meeting_world.py``), all non-admin, on a
restricted meeting whose title is :data:`SECRET` and whose transcript holds
:data:`PHRASE`; Editor and Deleter also hold ``add_issues`` here:

- ``participant`` takes part but only views meetings (403 for every op);
- ``member`` views meetings but does not take part, ``agent`` takes part
  and works for ``member``: "not found" for every op, and the agent's write
  also leaves one held ``on_behalf_of_refused`` row;
- ``outsider`` has no membership, ``scoped`` a key limited to the other project;
- ``agent_for_viewer`` takes part with Editor rights and works for
  ``participant``, who may open the meeting but not manage it (403);
- ``agent_for_deleter`` works for ``deleter``, who takes part: its writes
  are recorded on behalf of that person; ``autonomous`` works for nobody;
  ``author`` uses a personal key.

Every refusal is checked for the absence of the title and the passage text,
and the stored passages and links are checked unchanged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.mcp.audit_hold import drain
from specivo.mcp.register.meeting_passages import specivo_edit_passage, specivo_link_passage
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_import_transcript
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.role import Role
from specivo.services import passage_link_reads
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, add_issue, build_world, forget_audit_throttle, join

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

SECRET = "Quarterly merger briefing"
PHRASE = "Saffron lighthouse protocol"
REF = "meeting:MPA/1"
TRANSCRIPT = f"Nok Sriwan: The {PHRASE} starts on Monday.\nAlex Kim: Agreed.\nNok Sriwan: Then we write it up.\n"
TAKING_PART = ("participant", "deleter", "agent", "agent_for_deleter", "autonomous", "agent_for_viewer")

Tool = Callable[..., Awaitable[str]]


async def _service_account(db: AsyncSession, w: World, name: str, works_for: str | None) -> None:
    person = w.user(works_for).id if works_for else None
    account = ServiceAccountFactory.build(
        login=f"mpa_{name}", display_name=f"MPA {name}", status="active", works_for_id=person
    )
    db.add(account)
    await db.flush()
    editor = (await db.execute(select(Role).where(Role.name == "MPA Editor"))).scalar_one()
    await join(db, account, w.project, editor)
    _key, raw = await ApiKeyService().create_key(db, account.id, f"mpa-{name}", check_scope_access=False)
    w.users[name] = account
    w.keys[name] = raw


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MPA")
    for name in ("MPA Editor", "MPA Deleter"):
        role = (await db_session.execute(select(Role).where(Role.name == name))).scalar_one()
        role.permissions = [*role.permissions, "add_issues"]
    await _service_account(db_session, w, "autonomous", None)
    await _service_account(db_session, w, "agent_for_viewer", "participant")
    await db_session.commit()
    clear_role_cache(db_session)
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MPA",
        title=SECRET,
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
        visibility="participants",
        participants=[w.user(name).login for name in TAKING_PART],
    )
    await call(w, "author", specivo_import_transcript, ref=REF, content=TRANSCRIPT, dry_run=False)
    await add_issue(db_session, w, "Rollout")
    return w


def _ops() -> list[tuple[Tool, dict[str, Any]]]:
    """One call of every op of both tools on passage 1."""
    link = {"ref": REF, "number": 1}
    return [
        (specivo_edit_passage, {**link, "op": "edit", "text": "Changed by someone."}),
        (specivo_edit_passage, {**link, "op": "split", "at": 5}),
        (specivo_edit_passage, {**link, "op": "merge", "force": True}),
        (specivo_edit_passage, {**link, "op": "delete"}),
        (specivo_link_passage, {**link, "op": "link", "target_ref": "MPA-1"}),
        (specivo_link_passage, {**link, "op": "unlink", "target_ref": "MPA-1"}),
        (specivo_link_passage, {**link, "op": "create_issue", "subject": "Leaked plan", "tracker": "MPA Task"}),
        (specivo_link_passage, {**link, "op": "decision", "title": "Ship", "statement": "We ship."}),
        (specivo_link_passage, {**link, "op": "action_item", "text": "Write it up"}),
    ]


async def _state(db: AsyncSession, w: World) -> tuple[list[tuple[int, str]], int, int]:
    """The passages (number, text), the passage links and the issues, read back through the services."""
    meeting = await db.scalar(
        select(Meeting).where(Meeting.project_id == w.project.id).execution_options(populate_existing=True)
    )
    assert meeting is not None
    conversation = await conversations.get(db, meeting.conversation_id)
    rows, _ = await conversations.TranscriptService().list_passages(
        db, conversation, w.user("author"), conversations.PassageFilters(), 0, 100
    )
    _links, links = await passage_link_reads.links_for_reader(db, meeting, w.user("author"))
    issues = len(list(await db.scalars(select(Issue.id).where(Issue.project_id == w.project.id))))
    return [(p.number, p.text) for p in rows], links, issues


def _hidden(text: str) -> None:
    assert SECRET not in text and PHRASE not in text, text


@pytest.mark.parametrize("who", ["member", "agent", "outsider", "scoped"])
async def test_every_op_is_not_found_for_who_may_not_open_the_meeting(
    world: World, db_session: AsyncSession, who: str
) -> None:
    before = await _state(db_session, world)
    for tool, kwargs in _ops():
        message = await refused_fresh(db_session, world, who, tool, **kwargs)
        _hidden(message)
        assert "not found" in message, message
        if who in ("member", "agent"):
            assert message.endswith(f"Meeting '{REF}' not found"), message
    assert await _state(db_session, world) == before


async def test_an_agent_refused_for_its_person_leaves_one_held_row_per_op(
    world: World, db_session: AsyncSession
) -> None:
    agent_id, member_id = world.user("agent").id, world.user("member").id
    for tool, kwargs in _ops():
        await drain()
        await forget_audit_throttle()
        _hidden(await refused_fresh(db_session, world, "agent", tool, **kwargs))
    rows = await audit_rows(db_session, agent_id, "on_behalf_of_refused")
    assert len(rows) == len(_ops())
    for row in rows:
        assert row.details["reason"] == "on_behalf_of_not_permitted"
        assert row.details["on_behalf_of"] == member_id and row.project_id == world.project.id
        assert row.resource_id is None and SECRET not in str(row.details) and PHRASE not in str(row.details)
    assert [
        r for r in await audit_rows(db_session, agent_id, "resource_access") if "passage" in r.details.get("tool", "")
    ] == []


async def test_a_viewer_and_an_agent_for_a_viewer_are_refused_with_the_reason(
    world: World, db_session: AsyncSession
) -> None:
    before = await _state(db_session, world)
    for tool, kwargs in _ops():
        own = await refused_fresh(db_session, world, "participant", tool, **kwargs)
        assert "You do not have permission to" in own, own
        agent = await refused_fresh(db_session, world, "agent_for_viewer", tool, **kwargs)
        if kwargs["op"] == "decision":
            # As on REST and in the decision tools: the agent's own manage_decisions check comes first.
            assert "You do not have permission to manage decisions" in agent, agent
            continue
        assert "The person this agent works for may not make this change." in agent, agent
    assert await _state(db_session, world) == before


async def test_an_agent_for_a_participant_writes_on_their_behalf(world: World, db_session: AsyncSession) -> None:
    agent_id, deleter_id = world.user("agent_for_deleter").id, world.user("deleter").id
    await call(world, "agent_for_deleter", specivo_edit_passage, ref=REF, number=2, op="edit", text="Agreed, Monday.")
    linked = await call(
        world, "agent_for_deleter", specivo_link_passage, ref=REF, number=2, op="link", target_ref="MPA-1"
    )
    assert linked.startswith(f"Linked p2 of {REF}.")
    created = await call(
        world,
        "agent_for_deleter",
        specivo_link_passage,
        ref=REF,
        number=3,
        op="create_issue",
        subject="Write it up",
        tracker="MPA Task",
    )
    assert created.startswith(f"Created MPA-2 from p3 of {REF}: the quote was not copied")
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None
    conversation = await conversations.get(db_session, meeting.conversation_id)
    history, _ = await conversations.RevisionReader().list_for_reader(db_session, conversation, world.user("author"))
    edit = next(r for r in history if r.action == "edit_text")
    assert edit.user is not None and edit.user.id == agent_id
    assert edit.on_behalf_of is not None and edit.on_behalf_of.id == deleter_id and not edit.autonomous
    links, _ = await passage_link_reads.links_for_reader(db_session, meeting, world.user("author"))
    assert {(k.parts[0].first, k.link_type) for k in links} == {(2, "discussed"), (3, "created_from")}
    for link in links:
        assert link.provenance.origin == "agent" and link.provenance.acting == "on_behalf_of"
        assert link.provenance.on_behalf_of is not None and link.provenance.on_behalf_of.id == deleter_id
    issue = await db_session.scalar(
        select(Issue).where(Issue.project_id == world.project.id, Issue.subject == "Write it up")
    )
    assert issue is not None and PHRASE not in (issue.description or "")
    rows = [r for r in await audit_rows(db_session, agent_id, "resource_access") if "passage" in r.details["tool"]]
    assert [r.details["op"] for r in rows] == ["edit", "link", "create_issue"]
    assert all(r.details["on_behalf_of"] == deleter_id for r in rows)
    assert await audit_rows(db_session, agent_id, "on_behalf_of_refused") == []


async def test_an_autonomous_agent_and_a_personal_key_are_recorded_as_such(
    world: World, db_session: AsyncSession
) -> None:
    await call(world, "autonomous", specivo_edit_passage, ref=REF, number=2, op="edit", text="Agreed by the bot.")
    await call(world, "author", specivo_edit_passage, ref=REF, number=3, op="edit", text="Then we write it up today.")
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == world.project.id))
    assert meeting is not None
    conversation = await conversations.get(db_session, meeting.conversation_id)
    history, _ = await conversations.RevisionReader().list_for_reader(db_session, conversation, world.user("author"))
    by_number = {r.passage_number: r for r in history if r.action == "edit_text"}
    bot, own = by_number[2], by_number[3]
    assert bot.autonomous and bot.on_behalf_of is None and bot.via_api_key
    assert own.user is not None and own.user.id == world.user("author").id and own.via_api_key
    assert own.on_behalf_of is not None and own.on_behalf_of.id == world.user("author").id
    rows = await audit_rows(db_session, world.user("autonomous").id, "resource_access")
    assert [r.details.get("autonomous") for r in rows if r.details.get("tool") == "edit_passage"] == [True]
