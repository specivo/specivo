"""The conversations services ask core only through the ports: with fakes registered, the fakes decide.

A fake ``People`` port names a user id that exists nowhere in core, and the
speaker service maps a label to it and names it from the fake alone, so
nothing behind the port was read. ``override`` restores what was registered.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.passage import Speaker
from specivo.conversations.services.speaker_service import SpeakerService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.schemas.meeting import ExternalParticipantOut, MeetingCreate, ParticipantUserOut
from specivo.services.meeting_conversation import conversation_of
from specivo.services.meeting_service import MeetingService
from tests.integration.meeting_world import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

NOBODY_IN_CORE = 1_900_000_001


class FakePeople:
    """Names one user that core does not have; knows no external participant."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def people_out(self, session: AsyncSession, reader: User, user_ids: set[int]) -> dict[int, Any]:
        self.asked.append("people_out")
        return {
            uid: ParticipantUserOut(id=uid, login="fake.dana", name="Dana From The Fake")
            if uid == NOBODY_IN_CORE
            else ParticipantUserOut(id=None, login=None, name="Someone")
            for uid in user_ids
        }

    async def actors_out(
        self, session: AsyncSession, reader: User, project_id: int, user_ids: set[int]
    ) -> dict[int, Any]:
        self.asked.append("actors_out")
        return await self.people_out(session, reader, user_ids)

    async def lock_users(self, session: AsyncSession, user_ids: Iterable[int], *, wait: bool = True) -> set[int]:
        return set(user_ids) & {NOBODY_IN_CORE}

    async def existing_ids(self, session: AsyncSession, kind: str, ids: Iterable[int]) -> set[int]:
        return set(ids) & {NOBODY_IN_CORE} if kind == "user" else set()

    async def listable_user_ids(self, session: AsyncSession, viewers: Sequence[User], user_ids: set[int]) -> set[int]:
        return user_ids & {NOBODY_IN_CORE}

    async def find_user(self, session: AsyncSession, viewers: Sequence[User], **_: Any) -> int | None:
        return None

    async def display_name(self, session: AsyncSession, user_id: int) -> str:
        return "Dana From The Fake"

    async def user_candidates(
        self, session: AsyncSession, project_id: int, viewers: Sequence[User], names: set[str], on_roster: Any
    ) -> list[ports.Candidate]:
        self.asked.append("user_candidates")
        return [ports.Candidate(("user", NOBODY_IN_CORE), "Dana Lee", "fake.dana", False)]

    async def lock_external_changes(self, session: AsyncSession, project_id: int) -> None:
        return None

    async def external_candidates(self, session: AsyncSession, *args: Any, **kwargs: Any) -> list[ports.Candidate]:
        return []

    async def externals_by_ids(self, session: AsyncSession, *args: Any) -> set[int]:
        return set()

    async def find_or_create_external(self, session: AsyncSession, *args: Any) -> int:
        raise AssertionError("not used")

    async def hold_externals(self, session: AsyncSession, project_id: int, ids: Iterable[int]) -> set[int]:
        return set()

    async def prune_externals(self, session: AsyncSession, project_id: int, ids: Sequence[int]) -> None:
        return None

    async def project_members(self, session: AsyncSession, project_id: int, user_ids: Iterable[int]) -> set[int]:
        return set()

    async def externals_out(self, session: AsyncSession, ids: Iterable[int]) -> dict[int, ExternalParticipantOut]:
        return {}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "CPF")


async def _meeting(db: AsyncSession, w: World) -> Meeting:
    data = MeetingCreate(title="Fake sync", starts_at=datetime(2026, 12, 3, 10, 0), timezone="Asia/Bangkok")
    meeting = await MeetingService().create(db, w.project, data, w.user("author"))
    await db.commit()
    return meeting


async def test_override_restores_the_registered_ports() -> None:
    before = ports.people()
    fake = FakePeople()
    with ports.override(people=fake):  # type: ignore[arg-type]
        assert ports.people() is fake
        assert ports.access() is not None
    assert ports.people() is before


async def test_speakers_are_matched_and_named_through_the_people_port(db_session: AsyncSession, world: World) -> None:
    meeting = await _meeting(db_session, world)
    conversation = await conversation_of(db_session, meeting)
    passages = [{"speaker": "Dana Lee", "start_ms": 0, "end_ms": 900, "text": "Hello."}]
    content = json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()
    await TranscriptService().import_(db_session, conversation, world.user("author"), TranscriptUpload(content=content))
    speaker = await db_session.scalar(select(Speaker).where(Speaker.conversation_id == conversation.id))
    assert speaker is not None and speaker.user_id is None  # nobody in core is called that

    # Unmap by hand, then match again with the fake: its candidate wins, a user core does not have.
    speaker.mapped_by = None
    await db_session.flush()
    fake = FakePeople()
    with ports.override(people=fake):  # type: ignore[arg-type]
        mapped = await SpeakerService().auto_match(db_session, conversation, world.user("author"))
        items, _total = await SpeakerService().list_for_reader(db_session, conversation, world.user("member"))
    assert mapped == 1
    assert speaker.user_id == NOBODY_IN_CORE
    assert items[0].name == "Dana From The Fake"
    assert "user_candidates" in fake.asked and "people_out" in fake.asked
