"""The speaker mapping screen of a meeting: its transcript's labels, who each one is, and mapping them.

Reads and writes go through the conversations speaker service, as the REST
routes do (``GET /{n}/speakers/``, ``PATCH /{n}/speakers/{id}/``), for a
reader the page already let in (``meeting_lookup.find_meeting``; writing
needs ``manage_meetings``, checked again by the service under the meeting's
lock):

- :meth:`SpeakerPages.rows`: every label with its passage count, its first
  passage as a sample quote, and its mapping with who made it.
- :meth:`SpeakerPages.map`: maps one label from the screen's ``target``
  token: ``u:<user id>``, ``x:<external participant id>``, ``n:<name>`` (a
  new external person, or a visible namesake), or ``none`` (nobody).
- :meth:`SpeakerPages.people`: the suggestions of the "mapped to" field:
  the meeting's participants first, then the project's members, then its
  external people, each only as the reader may see them, and "New external
  person" for the name typed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pydantic

from specivo.conversations import api as conversations
from specivo.conversations.schemas.speaker import SpeakerMappingIn
from specivo.core.constants import EXTERNAL_NAME_MAX
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.services.external_participant_service import ExternalParticipantService
from specivo.services.meeting_participants import participants_out
from specivo.services.project_service import ProjectService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.schemas.speaker import SpeakerOut
    from specivo.conversations.schemas.transcript import PassageOut
    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting import ParticipantOut

#: Labels listed on the screen; a transcript with more shows the first ones and says so.
SPEAKER_ROWS = 500
#: The longest sample quote, in characters.
SAMPLE_CHARS = 240

GROUP_PARTICIPANT = "participant"
GROUP_MEMBER = "member"
GROUP_GUEST = "guest"
GROUP_NEW = "new"

_speakers = conversations.SpeakerService()
_transcripts = conversations.TranscriptService()
_projects = ProjectService()
_guests = ExternalParticipantService()


@dataclass(frozen=True, slots=True)
class SpeakerRow:
    """One label on the screen: the speaker, its first passage, and how it is mapped."""

    speaker: SpeakerOut
    sample: PassageOut | None

    @property
    def unmapped(self) -> bool:
        """Nobody decided who the label is yet (a label mapped to "nobody" on purpose is decided)."""
        return self.speaker.mapped_by is None

    @property
    def quote(self) -> str:
        if self.sample is None:
            return ""
        text = self.sample.text
        return text if len(text) <= SAMPLE_CHARS else text[: SAMPLE_CHARS - 1].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class PersonChoice:
    """A suggestion of the "mapped to" field: the token it posts, the name, and its group."""

    value: str
    label: str
    group: str


def mapping_from_token(token: str) -> SpeakerMappingIn:
    """The mapping a ``target`` token names (see the module docstring); 422 for a malformed one."""
    kind, _sep, rest = token.strip().partition(":")
    try:
        if kind == "none" and not rest:
            return SpeakerMappingIn()
        if kind == "u" and rest.isdigit():
            return SpeakerMappingIn(user_id=int(rest))
        if kind == "x" and rest.isdigit():
            return SpeakerMappingIn(external_participant_id=int(rest))
        if kind == "n" and rest.strip():
            return SpeakerMappingIn(external_name=rest)
    except pydantic.ValidationError as exc:
        raise ValidationError(_("This name cannot be used for a person."), field="target") from exc
    raise ValidationError(_("Choose a person from the list."), field="target")


def _matches(name: str, q: str) -> bool:
    return not q or q.casefold() in name.casefold()


class SpeakerPages:
    """See the module docstring."""

    async def rows(
        self, session: AsyncSession, meeting: Meeting, reader: User, *, speaker_id: int | None = None
    ) -> tuple[list[SpeakerRow], int]:
        """The labels of *meeting*'s transcript (at most :data:`SPEAKER_ROWS`), and how many there are."""
        conversation = await conversations.get(session, meeting.conversation_id)
        if speaker_id is not None:
            speakers = [await _speakers.get_for_reader(session, conversation, speaker_id, reader)]
            total = 1
        else:
            speakers, total = await _speakers.list_for_reader(session, conversation, reader, limit=SPEAKER_ROWS)
        numbers = tuple(s.sample_passage_number for s in speakers if s.sample_passage_number is not None)
        samples: dict[int, PassageOut] = {}
        if numbers:
            found, _count = await _transcripts.list_passages(
                session, conversation, reader, conversations.PassageFilters(numbers=numbers), 0, len(numbers)
            )
            samples = {p.number: p for p in found}
        rows = [
            SpeakerRow(s, samples.get(s.sample_passage_number) if s.sample_passage_number is not None else None)
            for s in speakers
        ]
        return rows, total

    async def map(
        self, session: AsyncSession, meeting: Meeting, speaker_id: int, token: str, actor: User
    ) -> SpeakerRow:
        """Map label *speaker_id* to the person *token* names; the row as *actor* sees it afterwards."""
        data = mapping_from_token(token)
        conversation = await conversations.get(session, meeting.conversation_id)
        await _speakers.map(session, conversation, speaker_id, data, actor)
        rows, _total = await self.rows(session, meeting, actor, speaker_id=speaker_id)
        return rows[0]

    async def people(
        self, session: AsyncSession, project: Project, meeting: Meeting, reader: User, q: str, offset: int, limit: int
    ) -> list[PersonChoice]:
        """A page of the suggestions for *q* (see the module docstring); "New external person" on the first page."""
        q = " ".join(q.split())
        listed, _people = await participants_out(session, reader, [meeting.id])
        choices = _participant_choices(listed.get(meeting.id, []), q)
        return await project_people(session, project, reader, q, offset, limit, first=choices)


async def project_people(
    session: AsyncSession,
    project: Project,
    reader: User,
    q: str,
    offset: int,
    limit: int,
    *,
    first: Sequence[PersonChoice] = (),
) -> list[PersonChoice]:
    """A page of the people *q* may mean: *first*, the project's members, its guests, and a new guest of that name."""
    q = " ".join(q.split())
    choices, wanted = list(first), offset + limit
    enough = wanted + len(choices)
    if len(choices) < wanted:
        members = await _projects.search_assignable_users(session, project, q, offset=0, limit=enough, people_only=True)
        choices += _member_choices(members)
    if len(choices) < wanted:
        guests, _total = await _guests.list_for_project(session, project.id, reader, q, 0, enough)
        choices += [PersonChoice(f"x:{g.id}", g.name, GROUP_GUEST) for g in guests]
    page = _unique(choices)[offset:wanted]
    if offset == 0 and q and len(q) <= EXTERNAL_NAME_MAX:
        page.append(PersonChoice(f"n:{q}", q, GROUP_NEW))
    return page


def _member_choices(members: Sequence[User]) -> list[PersonChoice]:
    """The members who may be named (the query kept active, real people only)."""
    return [PersonChoice(f"u:{u.id}", u.display_name or u.login, GROUP_MEMBER) for u in members]


def _unique(choices: list[PersonChoice]) -> list[PersonChoice]:
    """*choices* without a person listed twice (a participant is also a member or a guest); the first stays."""
    unique: dict[str, PersonChoice] = {}
    for choice in choices:
        unique.setdefault(choice.value, choice)
    return list(unique.values())


def _participant_choices(participants: Sequence[ParticipantOut], q: str) -> list[PersonChoice]:
    """The meeting's participants whose name contains *q*, as the reader sees them (hidden users left out)."""
    choices: list[PersonChoice] = []
    for entry in participants:
        if entry.user is not None and entry.user.id is not None:
            value, name = f"u:{entry.user.id}", entry.user.name
        elif entry.external is not None:
            value, name = f"x:{entry.external.id}", entry.external.name
        else:
            continue
        if _matches(name, q):
            choices.append(PersonChoice(value, name, GROUP_PARTICIPANT))
    return choices
