"""The nightly orphan sweep: drift made by hand is repaired and audited once; orphans are reported.

- A ``conversation_members`` row removed by hand from a restricted meeting
  comes back, with one ``conversation_access_repaired`` audit row; a second
  run finds nothing and writes nothing.
- An ``access`` changed by hand is set back to the meeting's.
- A conversation whose project is gone, one whose meeting is gone, and a
  member row of a user who no longer exists are reported
  (``conversation_orphan_found``); the member row is removed.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.conversation_orphans import sweep_and_audit
from specivo.tasks import celery_app
from tests.integration.meeting_world import World, build_world, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

GONE_ID = 2_000_000_000


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CVS")


async def _by_number(db: AsyncSession, w: World, number: int) -> Meeting:
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == w.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


async def _members(db: AsyncSession, conversation_id: int) -> dict[int, str]:
    return await conversations.members(db, conversation_id)


async def _audit(db: AsyncSession, event: str, conversation_id: int) -> list[SecurityAuditLog]:
    rows = await db.execute(
        select(SecurityAuditLog).where(
            SecurityAuditLog.event_type == event,
            SecurityAuditLog.resource_type == "conversation",
            SecurityAuditLog.resource_id == conversation_id,
        )
    )
    return list(rows.scalars())


def _mine(findings: list[conversations.Finding], *conversation_ids: int) -> list[tuple[str, int]]:
    return sorted((f.finding, f.conversation_id) for f in findings if f.conversation_id in conversation_ids)


async def _sweep(db: AsyncSession) -> list[conversations.Finding]:
    return await conversations.sweep_orphans(db)


async def test_a_member_row_removed_by_hand_is_repaired_and_audited_once(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    body = await create_meeting(
        client, world, visibility="participants", participants=[{"user_id": world.user("member").id}]
    )
    meeting = await _by_number(db_session, world, body["number"])
    cid = meeting.conversation_id
    expected = await _members(db_session, cid)
    assert expected == {world.user("author").id: "owner", world.user("member").id: "member"}

    await db_session.execute(
        delete(ConversationMember).where(
            ConversationMember.conversation_id == cid, ConversationMember.user_id == world.user("member").id
        )
    )
    assert await sweep_and_audit(db_session) >= 1
    assert await _members(db_session, cid) == expected
    rows = await _audit(db_session, "conversation_access_repaired", cid)
    assert len(rows) == 1
    details = rows[0].details or {}
    assert details["added"] == [world.user("member").id] and details["removed"] == []
    assert details["access_before"] == details["access_after"] == "members"
    assert rows[0].project_id == world.project.id

    # A second run finds nothing more of it and audits nothing.
    assert _mine(await _sweep(db_session), cid) == []
    await sweep_and_audit(db_session)
    assert len(await _audit(db_session, "conversation_access_repaired", cid)) == 1


async def test_access_changed_by_hand_is_set_back_to_the_meetings(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    body = await create_meeting(
        client, world, visibility="participants", participants=[{"user_id": world.user("member").id}]
    )
    cid = (await _by_number(db_session, world, body["number"])).conversation_id
    await db_session.execute(update(Conversation).where(Conversation.id == cid).values(access="project"))
    findings = await _sweep(db_session)
    assert _mine(findings, cid) == [("access_repaired", cid)]
    found = next(f for f in findings if f.conversation_id == cid)
    assert (found.details["access_before"], found.details["access_after"]) == ("project", "members")
    assert (await conversations.get(db_session, cid)).access == "members"


async def test_orphans_are_reported(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    # A conversation of a project that no longer exists (a soft reference left behind).
    gone_project = await conversations.create(
        db_session, project_id=GONE_ID, kind=conversations.KIND_MEETING, title="Left behind"
    )
    # A meeting conversation whose meeting is gone.
    no_owner = await conversations.create(
        db_session, project_id=world.project.id, kind=conversations.KIND_MEETING, number=999, title="No meeting"
    )
    # A member row of a user who no longer exists, on a live meeting's conversation.
    body = await create_meeting(client, world)
    live = (await _by_number(db_session, world, body["number"])).conversation_id
    db_session.add(
        ConversationMember(
            conversation_id=live, user_id=GONE_ID, role="member", origin=conversations.ORIGIN_MEETING_ROSTER
        )
    )
    await db_session.flush()

    await sweep_and_audit(db_session)
    assert len(await _audit(db_session, "conversation_orphan_found", gone_project.id)) == 1
    assert (await _audit(db_session, "conversation_orphan_found", gone_project.id))[0].project_id is None
    assert len(await _audit(db_session, "conversation_orphan_found", no_owner.id)) == 1
    gone_user = await _audit(db_session, "conversation_orphan_found", live)
    assert [(r.details or {}).get("finding") for r in gone_user] == ["member_user_gone"]
    assert (gone_user[0].details or {})["user_id"] == GONE_ID
    # The sweep removed the row as a reference to a gone user, before the access check: nothing left to repair.
    assert GONE_ID not in await _members(db_session, live)
    assert await _audit(db_session, "conversation_access_repaired", live) == []


async def test_the_sweep_runs_nightly() -> None:
    entry = celery_app.conf.beat_schedule["sweep-conversation-orphans"]
    assert entry["task"] == "specivo.tasks.conversations.sweep_conversation_orphans"
    assert entry["task"] in celery_app.tasks


async def test_the_task_commits_batch_by_batch(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    ids = []
    for _ in range(2):
        body = await create_meeting(
            client, world, visibility="participants", participants=[{"user_id": world.user("member").id}]
        )
        ids.append((await _by_number(db_session, world, body["number"])).conversation_id)
    member_id = world.user("member").id
    await db_session.execute(delete(ConversationMember).where(ConversationMember.user_id == member_id))
    assert await sweep_and_audit(db_session, commit=True, batch=1) >= 2
    for cid in ids:
        assert member_id in await _members(db_session, cid)
        assert len(await _audit(db_session, "conversation_access_repaired", cid)) == 1
