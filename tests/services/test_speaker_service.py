"""Speaker mapping against the database: the matching order, ambiguity, idempotency and what a mapping grants.

Each matching step is checked with a fixture in which an earlier step finds
someone too (the earlier one wins), and with two people of one name at that
step (the label stays unmapped). Automatic matching never changes a mapping a
person made (to someone or to nobody), and a second run changes nothing. A
replace import keeps the hand-made mappings of labels it still has. A user
mapped as a speaker of a restricted meeting does not open it by that alone.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import PassageRevision, Speaker
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.conversations.services import speaker_service
from specivo.conversations.services.speaker_service import PersonKey, SpeakerService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.security_audit import SecurityAuditLog
from specivo.schemas.meeting import MeetingCreate, ParticipantIn
from specivo.services.meeting_conversation import conversation_of
from specivo.services.meeting_service import MeetingService
from specivo.services.meeting_visibility import is_visible
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.meeting_world import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_meetings = MeetingService()
_transcripts = TranscriptService()
_speakers = SpeakerService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSV")


async def _meeting(db: AsyncSession, w: World, *participants: str, visibility: str = "project") -> Meeting:
    data = MeetingCreate(
        title="Release sync",
        starts_at=datetime(2026, 12, 3, 10, 0),
        timezone="Asia/Bangkok",
        visibility=visibility,  # type: ignore[arg-type]
        participants=[ParticipantIn(user_id=w.user(p).id) for p in participants],
    )
    meeting = await _meetings.create(db, w.project, data, w.user("author"))
    await db.commit()
    return meeting


def _transcript(labels: Sequence[str]) -> bytes:
    passages = [
        {"speaker": label, "start_ms": i * 1000, "end_ms": i * 1000 + 900, "text": f"Line {i}."}
        for i, label in enumerate(labels)
    ]
    return json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()


async def _import(db: AsyncSession, w: World, meeting: Meeting, labels: Sequence[str], mode: str = "replace") -> None:
    upload = TranscriptUpload(content=_transcript(labels), mode=mode)  # type: ignore[arg-type]
    await _transcripts.import_(db, await conversation_of(db, meeting), w.user("author"), upload)
    await db.commit()


async def _speakers_of(db: AsyncSession, meeting: Meeting) -> dict[str, Speaker]:
    rows = await db.execute(
        select(Speaker)
        .where(Speaker.conversation_id == meeting.conversation_id)
        .execution_options(populate_existing=True)
    )
    return {s.label: s for s in rows.scalars()}


def _key(speaker: Speaker) -> PersonKey | None:
    if speaker.user_id is not None:
        return ("user", speaker.user_id)
    if speaker.external_participant_id is not None:
        return ("external", speaker.external_participant_id)
    return None


def _state(speakers: dict[str, Speaker]) -> dict[str, tuple[object, ...]]:
    return {label: (_key(s), s.mapped_by, s.mapped_by_id, s.updated_at) for label, s in speakers.items()}


async def _name(db: AsyncSession, w: World, who: str, display_name: str) -> None:
    w.user(who).display_name = display_name
    await db.commit()


async def _external(db: AsyncSession, w: World, name: str) -> ExternalParticipant:
    row = ExternalParticipant(project_id=w.project.id, name=name, origin="person")
    db.add(row)
    await db.commit()
    return row


async def _map(db: AsyncSession, w: World, meeting: Meeting, label: str, who: str = "author", **body: object) -> None:
    speaker = (await _speakers_of(db, meeting))[label]
    await _speakers.map(
        db, await conversation_of(db, meeting), speaker.id, SpeakerMappingIn.model_validate(body), w.user(who)
    )
    await db.commit()


# ---------------------------------------------------------------------------
# The matching order
# ---------------------------------------------------------------------------


async def test_criterion_1_a_participant_by_display_name_and_a_diarisation_label(
    db_session: AsyncSession, world: World
) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim", "SPEAKER_01", "Alex Kim"])

    speakers = await _speakers_of(db_session, meeting)
    assert _key(speakers["Alex Kim"]) == ("user", world.user("participant").id)
    assert speakers["Alex Kim"].mapped_by == "auto"
    assert speakers["Alex Kim"].mapped_by_id is None
    assert _key(speakers["SPEAKER_01"]) is None and speakers["SPEAKER_01"].mapped_by is None


async def test_a_participant_wins_over_project_members_and_external_participants(
    db_session: AsyncSession, world: World
) -> None:
    # Two members (one a participant) and an external participant share the name.
    await _name(db_session, world, "participant", "Alex Kim")
    await _name(db_session, world, "manager", "Alex Kim")
    await _external(db_session, world, "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim"])
    assert _key((await _speakers_of(db_session, meeting))["Alex Kim"]) == ("user", world.user("participant").id)


async def test_a_participant_by_login(db_session: AsyncSession, world: World) -> None:
    login = world.user("participant").login
    # A member's display name equal to the participant's login comes later.
    await _name(db_session, world, "member", login)
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, [login.upper()])
    assert _key((await _speakers_of(db_session, meeting))[login.upper()]) == ("user", world.user("participant").id)


async def test_a_participant_display_name_wins_over_a_participant_login(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "member", world.user("participant").login)
    meeting = await _meeting(db_session, world, "participant", "member")
    await _import(db_session, world, meeting, [world.user("participant").login])
    assert _key((await _speakers_of(db_session, meeting))[world.user("participant").login]) == (
        "user",
        world.user("member").id,
    )


async def test_a_project_member_by_display_name_then_login(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "member", "Priya Nair")
    await _external(db_session, world, "Priya Nair")
    meeting = await _meeting(db_session, world)
    deleter_login = world.user("deleter").login
    await _import(db_session, world, meeting, ["Priya Nair", deleter_login])
    speakers = await _speakers_of(db_session, meeting)
    assert _key(speakers["Priya Nair"]) == ("user", world.user("member").id)
    assert _key(speakers[deleter_login]) == ("user", world.user("deleter").id)


async def test_an_external_participant_by_name(db_session: AsyncSession, world: World) -> None:
    guest = await _external(db_session, world, "Somchai Jaidee")
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["SOMCHAI JAIDEE", "Somchai"])
    speakers = await _speakers_of(db_session, meeting)
    assert _key(speakers["SOMCHAI JAIDEE"]) == ("external", guest.id)
    assert _key(speakers["Somchai"]) is None


async def test_service_accounts_and_diarisation_labels_never_match(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "member", "Speaker 1")
    meeting = await _meeting(db_session, world, "agent")
    await _import(db_session, world, meeting, ["Speaker 1", world.user("agent").display_name or ""])
    assert all(_key(s) is None for s in (await _speakers_of(db_session, meeting)).values())


# ---------------------------------------------------------------------------
# Ambiguity at each step
# ---------------------------------------------------------------------------


async def test_criterion_2_two_project_members_of_one_name_stay_unmapped(
    db_session: AsyncSession, world: World
) -> None:
    await _name(db_session, world, "member", "Sam Lee")
    await _name(db_session, world, "manager", "Sam Lee")
    await _external(db_session, world, "Sam Lee")
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["Sam Lee"])
    speaker = (await _speakers_of(db_session, meeting))["Sam Lee"]
    # The ambiguous step stops the search: the external participant of that name is not taken either.
    assert _key(speaker) is None and speaker.mapped_by is None


async def test_two_participants_of_one_name_stay_unmapped(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Sam Lee")
    await _name(db_session, world, "member", "Sam Lee")
    meeting = await _meeting(db_session, world, "participant", "member")
    await _import(db_session, world, meeting, ["Sam Lee"])
    assert _key((await _speakers_of(db_session, meeting))["Sam Lee"]) is None


async def test_two_external_participants_of_one_name_stay_unmapped(db_session: AsyncSession, world: World) -> None:
    await _external(db_session, world, "Kanya Srisuk")
    await _external(db_session, world, "kanya srisuk")
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["Kanya Srisuk"])
    assert _key((await _speakers_of(db_session, meeting))["Kanya Srisuk"]) is None


async def test_a_namesake_the_importer_may_not_see_is_not_matched(db_session: AsyncSession, world: World) -> None:
    """A guest named only in a restricted meeting is no candidate for someone who cannot open that meeting."""
    restricted = await _meeting(db_session, world, "participant", visibility="participants")
    await _meetings.replace_participants(
        db_session,
        restricted,
        [ParticipantIn(user_id=world.user("participant").id), ParticipantIn(external_name="Kanya Srisuk")],
        world.user("author"),
    )
    await db_session.commit()
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["Kanya Srisuk"])
    speaker = (await _speakers_of(db_session, meeting))["Kanya Srisuk"]
    # The author made the restricted meeting and sees the guest.
    assert speaker.external_participant_id is not None

    # A run for a member who cannot open the restricted meeting does not find the guest.
    speaker.external_participant_id = None
    speaker.mapped_by = None
    await db_session.commit()
    assert await _speakers.auto_match(db_session, await conversation_of(db_session, meeting), world.user("member")) == 0
    assert _key((await _speakers_of(db_session, meeting))["Kanya Srisuk"]) is None


# ---------------------------------------------------------------------------
# Idempotency and hand-made mappings
# ---------------------------------------------------------------------------


async def test_auto_match_twice_changes_nothing(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim", "Priya Nair", "SPEAKER_00"])
    before = {
        label: (_key(s), s.mapped_by, s.updated_at) for label, s in (await _speakers_of(db_session, meeting)).items()
    }
    assert await _speakers.auto_match(db_session, await conversation_of(db_session, meeting), world.user("author")) == 0
    await db_session.commit()
    after = {
        label: (_key(s), s.mapped_by, s.updated_at) for label, s in (await _speakers_of(db_session, meeting)).items()
    }
    assert after == before


async def test_auto_match_never_overrides_a_person_mapping(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim", "Priya Nair"])
    await _map(db_session, world, meeting, "Alex Kim", user_id=world.user("member").id)
    await _map(db_session, world, meeting, "Priya Nair")  # nobody, on purpose
    # Priya Nair now matches a member exactly; neither mapping moves on a new run or an append.
    await _name(db_session, world, "manager", "Priya Nair")
    assert await _speakers.auto_match(db_session, await conversation_of(db_session, meeting), world.user("author")) == 0
    await _import(db_session, world, meeting, ["Alex Kim", "Priya Nair"], mode="append")
    speakers = await _speakers_of(db_session, meeting)
    assert _key(speakers["Alex Kim"]) == ("user", world.user("member").id)
    assert speakers["Alex Kim"].mapped_by == "person"
    assert speakers["Alex Kim"].mapped_by_id == world.user("author").id
    assert _key(speakers["Priya Nair"]) is None and speakers["Priya Nair"].mapped_by == "person"


async def test_remap_an_automatic_match_to_nobody(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim"])
    await _map(db_session, world, meeting, "Alex Kim")
    speaker = (await _speakers_of(db_session, meeting))["Alex Kim"]
    assert _key(speaker) is None and speaker.mapped_by == "person"


async def test_criterion_5_a_replace_keeps_hand_made_mappings_of_labels_it_still_has(
    db_session: AsyncSession, world: World
) -> None:
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["Priya Nair", "SPEAKER_01", "SPEAKER_02"])
    await _map(db_session, world, meeting, "SPEAKER_01", user_id=world.user("member").id)
    await _map(db_session, world, meeting, "SPEAKER_02", external_name="Chanida Boonmee")
    kept_id = (await _speakers_of(db_session, meeting))["SPEAKER_01"].id

    await _import(db_session, world, meeting, ["SPEAKER_01", "Somchai Jaidee"])
    speakers = await _speakers_of(db_session, meeting)
    assert set(speakers) == {"SPEAKER_01", "Somchai Jaidee"}
    assert speakers["SPEAKER_01"].id == kept_id
    assert _key(speakers["SPEAKER_01"]) == ("user", world.user("member").id)
    assert speakers["SPEAKER_01"].mapped_by == "person"


async def test_the_series_memory_comes_first(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    remembered = world.user("member").id

    async def memory(_db: AsyncSession, _meeting: Meeting, speakers: Sequence[Speaker]) -> dict[int, PersonKey]:
        return {s.id: ("user", remembered) for s in speakers if s.label == "Alex Kim"}

    speaker_service.register_series_memory(memory)
    try:
        meeting = await _meeting(db_session, world, "participant")
        await _import(db_session, world, meeting, ["Alex Kim"])
    finally:
        speaker_service.unregister_series_memory(memory)
    speaker = (await _speakers_of(db_session, meeting))["Alex Kim"]
    assert _key(speaker) == ("user", remembered) and speaker.mapped_by == "series"


# ---------------------------------------------------------------------------
# What a mapping grants and writes
# ---------------------------------------------------------------------------


async def test_criterion_6_a_mapped_speaker_does_not_open_a_restricted_meeting(
    db_session: AsyncSession, world: World
) -> None:
    meeting = await _meeting(db_session, world, "participant", visibility="participants")
    await _import(db_session, world, meeting, ["Priya Nair", "SPEAKER_01"])
    member = world.user("member")
    await _name(db_session, world, "member", "Priya Nair")
    await _map(db_session, world, meeting, "SPEAKER_01", user_id=member.id)
    await _speakers.auto_match(db_session, await conversation_of(db_session, meeting), world.user("author"))
    await db_session.commit()
    speakers = await _speakers_of(db_session, meeting)
    assert _key(speakers["SPEAKER_01"]) == ("user", member.id)
    assert not await is_visible(db_session, meeting, member)
    participants = await db_session.scalar(
        select(func.count()).where(MeetingParticipant.meeting_id == meeting.id, MeetingParticipant.user_id == member.id)
    )
    assert participants == 0

    # Only the explicit flag makes them a participant.
    await _map(db_session, world, meeting, "SPEAKER_01", user_id=member.id, add_participant=True)
    assert await is_visible(db_session, meeting, member)


async def test_a_mapping_writes_an_audit_row_and_no_revision(db_session: AsyncSession, world: World) -> None:
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["SPEAKER_01"])
    revisions = await db_session.scalar(
        select(func.count()).where(PassageRevision.conversation_id == meeting.conversation_id)
    )
    await _map(db_session, world, meeting, "SPEAKER_01", external_name="Chanida Boonmee")
    assert (
        await db_session.scalar(select(func.count()).where(PassageRevision.conversation_id == meeting.conversation_id))
        == revisions
    )
    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(SecurityAuditLog.event_type == "meeting_speaker_mapped")
                )
            )
        ).scalars()
    )
    assert len(rows) == 1
    assert rows[0].resource_id == meeting.id and rows[0].user_id == world.user("author").id
    assert rows[0].details["target"] == "external" and rows[0].details["number"] == meeting.number
    assert "Chanida" not in json.dumps(rows[0].details) and "SPEAKER" not in json.dumps(rows[0].details)


async def test_a_restricted_meeting_that_stops_naming_a_guest_prunes_them(
    db_session: AsyncSession, world: World
) -> None:
    restricted = await _meeting(db_session, world, "participant", visibility="participants")
    await _import(db_session, world, restricted, ["SPEAKER_01"])
    await _map(db_session, world, restricted, "SPEAKER_01", external_name="Chanida Boonmee")
    guest_id = (await _speakers_of(db_session, restricted))["SPEAKER_01"].external_participant_id
    assert guest_id is not None
    await _map(db_session, world, restricted, "SPEAKER_01")
    assert await db_session.get(ExternalParticipant, guest_id, populate_existing=True) is None

    # In an open meeting the guest stays in the directory.
    open_meeting = await _meeting(db_session, world)
    await _import(db_session, world, open_meeting, ["SPEAKER_01"])
    await _map(db_session, world, open_meeting, "SPEAKER_01", external_name="Chanida Boonmee")
    guest_id = (await _speakers_of(db_session, open_meeting))["SPEAKER_01"].external_participant_id
    await _map(db_session, world, open_meeting, "SPEAKER_01")
    assert await db_session.get(ExternalParticipant, guest_id, populate_existing=True) is not None


async def test_the_speaker_list_takes_a_constant_number_of_queries(db_session: AsyncSession, world: World) -> None:
    small = await _meeting(db_session, world)
    await _import(db_session, world, small, ["SPEAKER_01", "SPEAKER_02"])
    await _map(db_session, world, small, "SPEAKER_01", user_id=world.user("member").id)
    large = await _meeting(db_session, world)
    labels = [f"SPEAKER_{i:02d}" for i in range(12)]
    await _import(db_session, world, large, labels)
    for i, label in enumerate(labels[:6]):
        await _map(db_session, world, large, label, external_name=f"Guest {i}")
    await _map(db_session, world, large, labels[7], user_id=world.user("member").id)
    await _map(db_session, world, large, labels[8], user_id=world.user("participant").id)
    reader = world.user("member")
    await _speakers.list_for_reader(
        db_session, await conversation_of(db_session, small), reader
    )  # warm the per-session permission caches
    with recorded_statements(db_session) as few:
        items, total = await _speakers.list_for_reader(db_session, await conversation_of(db_session, small), reader)
    assert total == 2 and len(items) == 2
    with recorded_statements(db_session) as many:
        items, total = await _speakers.list_for_reader(db_session, await conversation_of(db_session, large), reader)
    assert total == 12 and len(items) == 12
    assert len(many) == len(few)
    assert [s.label for s in items] == labels
    assert items[0].sample_passage_number is not None and items[0].passage_count == 1


# ---------------------------------------------------------------------------
# After review: guests of the meeting, tiers, kinds of mappings, the series memory, pruning
# ---------------------------------------------------------------------------


async def test_a_guest_of_the_meeting_wins_over_a_project_member(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "member", "Alex Kim")
    meeting = await _meeting(db_session, world)
    await _meetings.replace_participants(
        db_session, meeting, [ParticipantIn(external_name="Alex Kim")], world.user("author")
    )
    await db_session.commit()
    guest_id = await db_session.scalar(
        select(MeetingParticipant.external_participant_id).where(MeetingParticipant.meeting_id == meeting.id)
    )
    # Another visible guest of that name elsewhere does not make the meeting's own guest ambiguous.
    await _external(db_session, world, "alex kim")
    await _import(db_session, world, meeting, ["Alex Kim"])
    assert _key((await _speakers_of(db_session, meeting))["Alex Kim"]) == ("external", guest_id)


async def test_a_member_display_name_wins_over_another_members_login(db_session: AsyncSession, world: World) -> None:
    login = world.user("deleter").login
    await _name(db_session, world, "member", login)
    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, [login])
    assert _key((await _speakers_of(db_session, meeting))[login]) == ("user", world.user("member").id)


@pytest.mark.parametrize("how", ["agent", "series", "auto", "person"])
async def test_auto_match_never_changes_an_existing_mapping(db_session: AsyncSession, world: World, how: str) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim"])
    speaker = (await _speakers_of(db_session, meeting))["Alex Kim"]
    speaker.user_id = world.user("deleter").id
    speaker.mapped_by = how
    await db_session.commit()
    before = _state(await _speakers_of(db_session, meeting))
    assert await _speakers.auto_match(db_session, await conversation_of(db_session, meeting), world.user("author")) == 0
    await db_session.commit()
    assert _state(await _speakers_of(db_session, meeting)) == before


async def test_an_automatic_match_is_not_redone_when_a_namesake_joins(db_session: AsyncSession, world: World) -> None:
    await _name(db_session, world, "participant", "Alex Kim")
    meeting = await _meeting(db_session, world, "participant")
    await _import(db_session, world, meeting, ["Alex Kim"])
    before = _state(await _speakers_of(db_session, meeting))
    await _name(db_session, world, "member", "Alex Kim")
    await _meetings.replace_participants(
        db_session,
        meeting,
        [ParticipantIn(user_id=world.user("participant").id), ParticipantIn(user_id=world.user("member").id)],
        world.user("author"),
    )
    await db_session.commit()
    await _import(db_session, world, meeting, ["Alex Kim"], mode="append")
    assert _state(await _speakers_of(db_session, meeting)) == before


async def test_the_series_memory_is_checked_like_the_other_steps(db_session: AsyncSession, world: World) -> None:
    """A remembered service account, an unknown user or another project's guest is not taken."""
    foreign = ExternalParticipant(project_id=world.other.id, name="Elsewhere Person", origin="person")
    db_session.add(foreign)
    await db_session.commit()
    remembered: dict[str, PersonKey] = {
        "One": ("user", world.user("agent").id),
        "Two": ("user", 987654321),
        "Three": ("external", foreign.id),
        "Four": ("user", world.user("member").id),
    }

    async def memory(_db: AsyncSession, _meeting: Meeting, speakers: Sequence[Speaker]) -> dict[int, PersonKey]:
        return {s.id: remembered[s.label] for s in speakers}

    speaker_service.register_series_memory(memory)
    try:
        meeting = await _meeting(db_session, world)
        await _import(db_session, world, meeting, list(remembered))
    finally:
        speaker_service.unregister_series_memory(memory)
    speakers = await _speakers_of(db_session, meeting)
    assert [_key(speakers[label]) for label in ("One", "Two", "Three")] == [None, None, None]
    assert _key(speakers["Four"]) == ("user", world.user("member").id) and speakers["Four"].mapped_by == "series"


async def test_a_guest_the_restricted_meeting_still_names_is_kept(db_session: AsyncSession, world: World) -> None:
    restricted = await _meeting(db_session, world, "participant", visibility="participants")
    await _import(db_session, world, restricted, ["SPEAKER_01", "SPEAKER_02", "SPEAKER_03"])
    await _map(db_session, world, restricted, "SPEAKER_01", external_name="Kanya Srisuk")
    await _map(db_session, world, restricted, "SPEAKER_02", external_name="Kanya Srisuk")
    await _map(db_session, world, restricted, "SPEAKER_03", external_name="Somchai Jaidee")
    speakers = await _speakers_of(db_session, restricted)
    kanya = speakers["SPEAKER_01"].external_participant_id
    somchai = speakers["SPEAKER_03"].external_participant_id
    assert kanya is not None and kanya == speakers["SPEAKER_02"].external_participant_id

    # Another speaker still maps to Kanya: kept.
    await _map(db_session, world, restricted, "SPEAKER_01")
    assert await db_session.get(ExternalParticipant, kanya, populate_existing=True) is not None
    # Remapped from Kanya to Somchai: Kanya is named nowhere any more and goes, Somchai stays.
    await _map(db_session, world, restricted, "SPEAKER_02", external_participant_id=somchai)
    assert await db_session.get(ExternalParticipant, kanya, populate_existing=True) is None
    assert await db_session.get(ExternalParticipant, somchai, populate_existing=True) is not None

    # A guest who is a participant of the meeting stays when the speaker is unmapped.
    await _meetings.replace_participants(
        db_session,
        restricted,
        [ParticipantIn(user_id=world.user("participant").id), ParticipantIn(external_participant_id=somchai)],
        world.user("author"),
    )
    await db_session.commit()
    await _map(db_session, world, restricted, "SPEAKER_02")
    await _map(db_session, world, restricted, "SPEAKER_03")
    assert await db_session.get(ExternalParticipant, somchai, populate_existing=True) is not None


async def test_a_guest_mapped_as_a_speaker_cannot_be_deleted(db_session: AsyncSession, world: World) -> None:
    from specivo.core.exceptions import AppError
    from specivo.services.external_participant_service import ExternalParticipantService

    meeting = await _meeting(db_session, world)
    await _import(db_session, world, meeting, ["SPEAKER_01"])
    await _map(db_session, world, meeting, "SPEAKER_01", external_name="Kanya Srisuk")
    guest_id = (await _speakers_of(db_session, meeting))["SPEAKER_01"].external_participant_id
    guest = await db_session.get(ExternalParticipant, guest_id)
    assert guest is not None
    with pytest.raises(AppError) as refused:
        await ExternalParticipantService().delete(db_session, guest)
    assert refused.value.code == "external_participant_in_use"
