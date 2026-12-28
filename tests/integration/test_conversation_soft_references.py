"""Deleting a user, an API key, an agent session, an external participant or an issue clears what ``conv`` keeps of it.

No foreign key crosses into schema ``conv``, so the delete paths do it in the
same transaction (``specivo.services.conversation_references``): through the
ORM (``session.delete``) and with an ORM ``delete()`` statement. A user's
delete also clears the API keys and agent sessions the database removes with
the user. A raw SQL delete leaves the ids behind; the readers show them as
deleted, and the nightly orphan sweep clears them and reports it.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.identity import ChatIdentity, IdentityMemory, LinkCode, MemberRemoval
from specivo.conversations.models.notice import NoticeText
from specivo.conversations.models.passage import PassageRevision
from specivo.conversations.models.request import Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.source import Source
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.meeting import ExternalParticipant
from specivo.models.user import User
from specivo.testing.factories.meeting import SpeakerFactory
from specivo.testing.factories.user import UserFactory
from tests.integration.conversation_helpers import import_transcript, meeting_row
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

GONE_ID = 2_000_000_000


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CSR")


@dataclass
class _Refs:
    conversation_id: int
    user: User
    key: ApiKey
    agent_session: AgentSession
    guest: ExternalParticipant
    speaker_id: int
    guest_speaker_id: int
    revision_id: uuid.UUID


async def _refs(db: AsyncSession, world: World) -> _Refs:
    """A conversation whose member, speaker and history name one user, their key and session, and a guest."""
    user = UserFactory.build()
    db.add(user)
    await db.flush()
    raw = secrets.token_hex(16)
    key = ApiKey(
        user_id=user.id, name="Notes bot", key_prefix=raw[:12], key_hash=hashlib.sha256(raw.encode()).hexdigest()
    )
    guest = ExternalParticipant(project_id=world.project.id, name="Dana Reyes")
    db.add_all([key, guest])
    await db.flush()
    agent_session = AgentSession(api_key_id=key.id, user_id=user.id, client_type="mcp")
    db.add(agent_session)
    await db.flush()
    conversation = await conversations.create(
        db, project_id=world.project.id, kind=conversations.KIND_MEETING, number=990, title="Soft references"
    )
    db.add(
        ConversationMember(
            conversation_id=conversation.id, user_id=user.id, role="member", origin=conversations.ORIGIN_MEETING_ROSTER
        )
    )
    # A speaker names one person: the user, mapped by them through their key; a second one names the guest.
    speaker = SpeakerFactory.build(
        conversation_id=conversation.id, user_id=user.id, mapped_by_id=user.id, mapped_via_api_key_id=key.id
    )
    guest_speaker = SpeakerFactory.build(conversation_id=conversation.id, external_participant_id=guest.id)
    revision = PassageRevision(
        kind=conversations.KIND_MEETING,
        id=uuid7_at(datetime(2026, 12, 3, 10, tzinfo=UTC)),
        conversation_id=conversation.id,
        action="edit_text",
        user_id=user.id,
        api_key_id=key.id,
        agent_session_id=agent_session.id,
        on_behalf_of_id=user.id,
    )
    db.add_all([speaker, guest_speaker, revision])
    await db.flush()
    return _Refs(conversation.id, user, key, agent_session, guest, speaker.id, guest_speaker.id, revision.id)


async def _state(db: AsyncSession, refs: _Refs) -> dict[str, object]:
    speaker = (
        await db.execute(
            text("SELECT user_id, mapped_by_id, mapped_via_api_key_id FROM conv.speakers WHERE id = :id"),
            {"id": refs.speaker_id},
        )
    ).one()
    guest = await db.scalar(
        text("SELECT external_participant_id FROM conv.speakers WHERE id = :id"), {"id": refs.guest_speaker_id}
    )
    revision = (
        await db.execute(
            text(
                "SELECT user_id, api_key_id, agent_session_id, on_behalf_of_id FROM conv.passage_revisions"
                " WHERE kind = 'meeting' AND id = :id"
            ),
            {"id": refs.revision_id},
        )
    ).one()
    members = await conversations.members(db, refs.conversation_id)
    return {
        "member": refs.user.id in members,
        "speaker_user": speaker.user_id,
        "speaker_mapped_by": speaker.mapped_by_id,
        "speaker_key": speaker.mapped_via_api_key_id,
        "speaker_guest": guest,
        "revision_user": revision.user_id,
        "revision_key": revision.api_key_id,
        "revision_session": revision.agent_session_id,
        "revision_on_behalf_of": revision.on_behalf_of_id,
    }


def _cleared(refs: _Refs, *gone: str) -> dict[str, object]:
    """The state with the columns of the *gone* kinds empty (a gone user also takes the member row)."""
    state: dict[str, object] = {
        "member": True,
        "speaker_user": refs.user.id,
        "speaker_mapped_by": refs.user.id,
        "speaker_key": refs.key.id,
        "speaker_guest": refs.guest.id,
        "revision_user": refs.user.id,
        "revision_key": refs.key.id,
        "revision_session": refs.agent_session.id,
        "revision_on_behalf_of": refs.user.id,
    }
    columns = {
        "user": ("speaker_user", "speaker_mapped_by", "revision_user", "revision_on_behalf_of"),
        "api_key": ("speaker_key", "revision_key"),
        "agent_session": ("revision_session",),
        "external_participant": ("speaker_guest",),
    }
    for kind in gone:
        for column in columns[kind]:
            state[column] = None
    if "user" in gone:
        state["member"] = False
    return state


def _target(refs: _Refs, kind: str) -> object:
    return {
        "user": refs.user,
        "api_key": refs.key,
        "agent_session": refs.agent_session,
        "external_participant": refs.guest,
    }[kind]


#: What deleting each kind of row clears: a user's delete takes their API keys and agent sessions along.
_GONE = {
    "user": ("user", "api_key", "agent_session"),
    "api_key": ("api_key", "agent_session"),  # the database deletes the key's sessions with it
    "agent_session": ("agent_session",),
    "external_participant": ("external_participant",),
}


@pytest.mark.parametrize("kind", list(_GONE))
async def test_an_orm_delete_clears_the_ids_in_the_same_transaction(
    db_session: AsyncSession, world: World, kind: str
) -> None:
    refs = await _refs(db_session, world)
    assert await _state(db_session, refs) == _cleared(refs)

    await db_session.delete(_target(refs, kind))
    await db_session.flush()

    assert await _state(db_session, refs) == _cleared(refs, *_GONE[kind])


@pytest.mark.parametrize("kind", list(_GONE))
async def test_an_orm_delete_statement_clears_the_ids_in_the_same_transaction(
    db_session: AsyncSession, world: World, kind: str
) -> None:
    refs = await _refs(db_session, world)
    target = _target(refs, kind)
    model = type(target)

    await db_session.execute(delete(model).where(model.id == target.id))  # type: ignore[attr-defined]

    assert await _state(db_session, refs) == _cleared(refs, *_GONE[kind])


async def test_what_is_known_of_a_deleted_persons_chat_accounts_goes_too(
    db_session: AsyncSession, world: World
) -> None:
    """The account stays, as the source's; the link, the open code, the removal and the memory do not."""
    refs = await _refs(db_session, world)
    source = Source(kind="telegram", name="Harbour bot")
    db_session.add(source)
    await db_session.flush()
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    account = {"source_id": source.id, "external_user_id": "501"}
    db_session.add_all(
        [
            ChatIdentity(**account, user_id=refs.user.id, verified_at=now, first_seen_at=now, last_seen_at=now),
            IdentityMemory(**account, project_id=world.project.id, external_participant_id=refs.guest.id),
            LinkCode(user_id=refs.user.id, code_hash="a" * 64, expires_at=now),
            MemberRemoval(conversation_id=refs.conversation_id, user_id=refs.user.id),
            NoticeText(language="en", version=1, text="We record.", created_by_id=refs.user.id),
        ]
    )
    await db_session.flush()
    await db_session.delete(refs.guest)
    await db_session.delete(refs.user)
    await db_session.flush()
    left = [
        await db_session.scalar(select(func.count()).select_from(model))
        for model in (ChatIdentity, IdentityMemory, LinkCode, MemberRemoval)
    ]
    assert left == [1, 0, 0, 0]
    assert await db_session.scalar(select(ChatIdentity.user_id)) is None
    author = await db_session.execute(select(NoticeText.text, NoticeText.created_by_id))
    assert [tuple(row) for row in author] == [("We record.", None)]


async def test_a_request_forgets_whom_and_what_it_names(db_session: AsyncSession, world: World) -> None:
    refs = await _refs(db_session, world)
    issue = await add_issue(db_session, world, "gate")
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    span = {"first_number": 1, "last_number": 1, "opened_at": now, "last_at": now, "waiting_since": now, "due_at": now}
    request = Request(
        conversation_id=refs.conversation_id,
        project_id=world.project.id,
        **span,
        status="linked",
        answered_at=now,
        issue_id=issue.id,
        assignee_id=refs.user.id,
        dismissed_by_id=refs.user.id,
        origin="agent",
        created_by_id=refs.user.id,
        created_via_api_key_id=refs.key.id,
        created_agent_session_id=refs.agent_session.id,
        created_on_behalf_of_id=refs.user.id,
    )
    db_session.add(request)
    await db_session.commit()
    # Behind the ORM's back: the nightly sweep clears it as a delete does.
    await db_session.execute(text("DELETE FROM issues WHERE id = :id"), {"id": issue.id})
    findings = await conversations.sweep_orphans(db_session)
    assert "issue" in {f.details.get("reference") for f in findings if f.conversation_id == refs.conversation_id}
    await db_session.delete(refs.user)
    await db_session.flush()
    await db_session.refresh(request)
    assert (request.status, request.issue_id) == ("answered", None)
    people = (request.assignee_id, request.dismissed_by_id, request.created_by_id, request.created_on_behalf_of_id)
    assert (*people, request.created_via_api_key_id, request.created_agent_session_id) == (None,) * 6


async def test_a_suggestion_forgets_who_made_and_who_decided_it(db_session: AsyncSession, world: World) -> None:
    refs = await _refs(db_session, world)
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    suggestion = RequestSuggestion(
        conversation_id=refs.conversation_id,
        kind="request",
        passage_numbers=[1],
        last_at=now,
        status="rejected",
        origin="agent",
        proposed_by_id=refs.user.id,
        proposed_via_api_key_id=refs.key.id,
        proposed_agent_session_id=refs.agent_session.id,
        proposed_on_behalf_of_id=refs.user.id,
        decided_by_id=refs.user.id,
        decided_via_api_key_id=refs.key.id,
        decided_on_behalf_of_id=refs.user.id,
        decided_at=now,
    )
    db_session.add(suggestion)
    await db_session.commit()
    await db_session.delete(refs.user)
    await db_session.flush()
    await db_session.refresh(suggestion)
    assert (
        suggestion.proposed_by_id,
        suggestion.proposed_via_api_key_id,
        suggestion.proposed_agent_session_id,
        suggestion.proposed_on_behalf_of_id,
        suggestion.decided_by_id,
        suggestion.decided_via_api_key_id,
        suggestion.decided_on_behalf_of_id,
    ) == (None,) * 7
    assert suggestion.status == "rejected"


async def test_an_orm_delete_statement_without_a_match_clears_nothing(db_session: AsyncSession, world: World) -> None:
    refs = await _refs(db_session, world)
    await db_session.execute(delete(User).where(User.id == GONE_ID))
    assert await _state(db_session, refs) == _cleared(refs)


@pytest.mark.parametrize("kind", list(_GONE))
async def test_a_raw_sql_delete_leaves_ids_the_sweep_clears_and_reports(
    db_session: AsyncSession, world: World, kind: str
) -> None:
    refs = await _refs(db_session, world)
    table = {"user": "users", "api_key": "api_keys", "agent_session": "agent_sessions"}.get(
        kind, "external_participants"
    )
    target_id = _target(refs, kind).id  # type: ignore[attr-defined]
    await db_session.execute(text(f"DELETE FROM {table} WHERE id = :id"), {"id": target_id})  # test constants
    assert await _state(db_session, refs) == _cleared(refs)  # nothing saw it

    findings = [f for f in await conversations.sweep_orphans(db_session) if f.conversation_id == refs.conversation_id]

    gone = _GONE[kind]
    assert await _state(db_session, refs) == _cleared(refs, *gone)
    reported = {f.details.get("reference") for f in findings if f.finding == "reference_gone"}
    assert reported == set(gone)
    if kind == "user":
        assert [f.details["user_id"] for f in findings if f.finding == "member_user_gone"] == [refs.user.id]
    # A second run finds nothing more.
    again = [f for f in await conversations.sweep_orphans(db_session) if f.conversation_id == refs.conversation_id]
    assert [f for f in again if f.finding in ("reference_gone", "member_user_gone")] == []


async def test_readers_show_a_dangling_id_as_deleted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = int((await create_meeting(client, world))["number"])
    await import_transcript(client, world, number)
    conversation_id = (await meeting_row(db_session, world, number)).conversation_id
    # Ids of rows that do not exist, as a raw SQL delete leaves them: one speaker a user, the other a guest.
    gone = {"user": GONE_ID, "key": GONE_ID, "c": conversation_id}
    await db_session.execute(
        text(
            "UPDATE conv.speakers SET user_id = :user, mapped_by_id = :user, mapped_via_api_key_id = :key"
            " WHERE conversation_id = :c AND label = 'Alex Kim'"
        ),
        gone,
    )
    await db_session.execute(
        text(
            "UPDATE conv.speakers SET external_participant_id = :user"
            " WHERE conversation_id = :c AND label <> 'Alex Kim'"
        ),
        gone,
    )
    await db_session.execute(
        text(
            "UPDATE conv.passage_revisions SET user_id = :user, api_key_id = :key, agent_session_id = :user"
            " WHERE conversation_id = :c"
        ),
        gone,
    )

    base = f"{world.base}{number}"
    speakers = await call(client, world, "author", "GET", f"{base}/speakers/")
    assert speakers.status_code == 200, speakers.text
    assert {s["label"] for s in speakers.json()["items"]} == {"Alex Kim", "Priya Nair"}
    # Nobody is named for a gone id: no user id, no guest (at most the anonymous "Someone").
    assert all((s.get("user") or {}).get("id") is None for s in speakers.json()["items"])
    assert all(s.get("external") is None for s in speakers.json()["items"])
    for path in ("passages/", "revisions/", ""):
        resp = await call(client, world, "author", "GET", f"{base}/{path}")
        assert resp.status_code == 200, (path, resp.text)


async def test_the_sweep_clears_nothing_in_a_conversation_whose_project_is_gone(
    db_session: AsyncSession, world: World
) -> None:
    """Such a conversation is reported whole; a reference cleared there would go without its finding."""
    refs = await _refs(db_session, world)
    await db_session.execute(
        text("UPDATE conv.conversations SET project_id = :p WHERE id = :c"),
        {"p": GONE_ID, "c": refs.conversation_id},
    )
    await db_session.execute(text("DELETE FROM agent_sessions WHERE id = :id"), {"id": refs.agent_session.id})

    findings = [f for f in await conversations.sweep_orphans(db_session) if f.conversation_id == refs.conversation_id]

    assert [f.finding for f in findings] == ["project_gone"]
    assert await _state(db_session, refs) == _cleared(refs)  # the dangling session id is still there
