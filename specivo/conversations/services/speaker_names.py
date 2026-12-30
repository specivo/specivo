"""How readers see the speakers of a conversation: their names, who they are, and who said so.

A user the reader may not list is never named by a speaker: the label stays.
The caller has checked that the reader may open the conversation.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.passage import MAPPED_PERSON, Speaker
from specivo.conversations.ports import PersonKey
from specivo.conversations.schemas.speaker import MappedBy, SpeakerOut

if TYPE_CHECKING:
    from specivo.conversations.schemas.people import ExternalParticipantOut, ParticipantUserOut
    from specivo.models.user import User


def _legacy_own_key(speaker: Speaker) -> bool:
    """Older mappings stored the actor again as the person the key acted for."""
    return speaker.mapped_by_id is not None and speaker.mapped_by_id == speaker.mapped_on_behalf_of_id


def mapping_author(speaker: Speaker) -> str | None:
    return MAPPED_PERSON if _legacy_own_key(speaker) else speaker.mapped_by


@dataclass(frozen=True, slots=True)
class SpeakerPeople:
    """Whom a list of speakers names, as one reader sees them."""

    users: dict[int, ParticipantUserOut]
    actors: dict[int, ParticipantUserOut]
    externals: dict[int, ExternalParticipantOut]


async def people_of(session: AsyncSession, reader: User, project_id: int, speakers: Sequence[Speaker]) -> SpeakerPeople:
    """The users *speakers* are (as *reader* sees them), who mapped them, and the external participants.

    Who mapped a label, and for whom, changed the transcript: named as its history names people
    (``People.actors_out``, only to readers inside the project).
    """
    user_ids = {s.user_id for s in speakers if s.user_id is not None}
    actor_ids = {uid for s in speakers for uid in (s.mapped_by_id, s.mapped_on_behalf_of_id) if uid is not None}
    external_ids = {s.external_participant_id for s in speakers if s.external_participant_id is not None}
    people = ports.people()
    return SpeakerPeople(
        await people.people_out(session, reader, user_ids),
        await people.actors_out(session, reader, project_id, actor_ids),
        await people.externals_out(session, external_ids),
    )


async def names_of_keys(session: AsyncSession, reader: User, keys: set[PersonKey]) -> dict[PersonKey, str]:
    """The name *reader* sees for each person of *keys* ("Someone" for a user they may not list)."""
    people = ports.people()
    users = await people.people_out(session, reader, {pid for kind, pid in keys if kind == "user"})
    guests = await people.externals_out(session, {pid for kind, pid in keys if kind == "external"})
    names: dict[PersonKey, str] = {("user", uid): person.name for uid, person in users.items()}
    names.update({("external", gid): guest.name for gid, guest in guests.items()})
    return names


def _person(people: dict[int, ParticipantUserOut], user_id: int | None) -> ParticipantUserOut | None:
    return people.get(user_id) if user_id is not None else None


def _name(label: str, user: ParticipantUserOut | None, external_name: str | None) -> str:
    """The user's display name when the reader may list them, the external participant's name, else the label."""
    if user is not None and user.id is not None:
        return user.name
    return external_name or label


def speaker_out(speaker: Speaker, passages: int, sample: int | None, people: SpeakerPeople) -> SpeakerOut:
    user = _person(people.users, speaker.user_id)
    external_id = speaker.external_participant_id
    external = people.externals.get(external_id) if external_id is not None else None
    how = mapping_author(speaker)
    via_api_key = speaker.mapped_via_api_key_id is not None
    return SpeakerOut(
        id=speaker.id,
        label=speaker.label,
        name=_name(speaker.label, user, external.name if external is not None else None),
        passage_count=passages,
        sample_passage_number=sample,
        user=user,
        external=external,
        mapped_by=cast("MappedBy | None", how),
        mapped_by_user=_person(people.actors, speaker.mapped_by_id),
        on_behalf_of=None if _legacy_own_key(speaker) else _person(people.actors, speaker.mapped_on_behalf_of_id),
        via_api_key=via_api_key,
        own_key=_legacy_own_key(speaker) or (how == MAPPED_PERSON and via_api_key),
        updated_at=speaker.updated_at,
    )


async def speaker_names(
    session: AsyncSession, reader: User, speakers: Iterable[tuple[int, str, int | None, int | None]]
) -> dict[int, str]:
    """The name *reader* sees for each speaker ``(id, label, user id, external participant id)``; see the module."""
    speakers = list(speakers)
    people = await ports.people().people_out(
        session, reader, {uid for _sid, _label, uid, _ext in speakers if uid is not None}
    )
    externals = await ports.people().externals_out(
        session, {ext for _sid, _label, _uid, ext in speakers if ext is not None}
    )
    return {
        sid: _name(label, _person(people, uid), externals[ext].name if ext in externals else None)
        for sid, label, uid, ext in speakers
    }


async def names_of_speakers(session: AsyncSession, reader: User, speaker_ids: Iterable[int]) -> dict[int, str]:
    """The name *reader* sees for each of *speaker_ids* (the caller checked they may read their conversations)."""
    ids = sorted(set(speaker_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Speaker.id, Speaker.label, Speaker.user_id, Speaker.external_participant_id).where(Speaker.id.in_(ids))
    )
    return await speaker_names(session, reader, [(sid, label, uid, ext) for sid, label, uid, ext in rows])
