"""Request and response schemas of a meeting's speakers: the labels of its transcript and who they are.

A speaker label ("Alex Kim", ``SPEAKER_01``) is mapped to a user, to an
external participant of the project, or to nobody. Labels are plain text,
returned exactly as written in the transcript.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.conversations.schemas.people import ExternalParticipantOut, ParticipantUserOut
from specivo.core.constants import EXTERNAL_NAME_MAX

#: ``auto`` (exact name match at import), ``series`` (the series remembered it), ``person`` (mapped by
#: a person signed in or using their own key), ``agent`` (an agent key); null for a label nobody mapped yet.
MappedBy = Literal["auto", "series", "person", "agent"]

#: The longest login a mapping may name.
LOGIN_MAX = 100


class PersonIn(BaseModel):
    """A person, by at most one of four ways to name them; none of them: nobody."""

    model_config = ConfigDict(extra="forbid")

    user_id: int | None = Field(default=None, gt=0, le=2_147_483_647)
    user_login: str | None = Field(default=None, min_length=1, max_length=LOGIN_MAX)
    external_participant_id: int | None = Field(default=None, gt=0, le=2_147_483_647)
    external_name: str | None = Field(default=None, max_length=EXTERNAL_NAME_MAX)

    @property
    def names_nobody(self) -> bool:
        return not any(v is not None for v in self._named())

    def _named(self) -> tuple[int | str | None, ...]:
        return (self.user_id, self.user_login, self.external_participant_id, self.external_name)

    @field_validator("external_name", "user_login")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("Must not be blank; send no target to map the label to nobody")
        return value

    @model_validator(mode="after")
    def _at_most_one(self) -> Self:
        if len([v for v in self._named() if v is not None]) > 1:
            raise ValueError(
                "Give at most one of user_id, user_login, external_participant_id and external_name "
                "(none maps the label to nobody)"
            )
        return self


class SpeakerMappingIn(PersonIn):
    """``PATCH /projects/{key}/meetings/{n}/speakers/{id}/``: who the label is.

    Give at most one of ``user_id``, ``user_login`` (a user), ``external_participant_id``
    (an external participant of the project) and ``external_name`` (an external
    participant found by name ignoring case among those the caller may see, or
    created). Give none of them to map the label to nobody. ``add_participant``
    also adds the mapped person to the meeting's participants when they are not
    one yet; without it, a mapping never grants anyone access to the meeting.
    """

    add_participant: bool = Field(default=False, description="Also make the mapped person a participant")

    @model_validator(mode="after")
    def _someone_to_add(self) -> Self:
        if self.add_participant and self.names_nobody:
            raise ValueError("add_participant needs a user or an external participant")
        return self


class SpeakerOut(BaseModel):
    """One speaker label of a meeting's transcript, with its passages and its mapping.

    ``name`` is what readers see for the label: the mapped user's display name
    (when the reader may list that user), the external participant's name,
    else the label itself. ``mapped_by_user`` and ``on_behalf_of`` are the
    actor and the person an agent acted for (``"Someone"`` without an id for
    a user the reader may not list); both are null for an automatic match.
    """

    id: int
    label: str
    name: str
    passage_count: int
    sample_passage_number: int | None = Field(description="The first passage of the label in reading order")
    user: ParticipantUserOut | None = None
    external: ExternalParticipantOut | None = None
    mapped_by: MappedBy | None = None
    mapped_by_user: ParticipantUserOut | None = None
    on_behalf_of: ParticipantUserOut | None = None
    via_api_key: bool = False
    own_key: bool = Field(default=False, description="Mapped by the person using their own API key")
    updated_at: datetime


#: How a previewed label would be mapped: ``kept`` (the transcript already has the label and keeps its
#: mapping), ``series`` (the series remembers it), ``auto`` (an exact name match); null: nobody yet.
ProposalHow = Literal["kept", "series", "auto"]


class SpeakerProposalOut(BaseModel):
    """A speaker label of a transcript preview and who it would be once imported; nothing is stored.

    ``name`` is the person as the reader sees them (null for nobody, also for a label kept as nobody).
    """

    label: str
    count: int
    name: str | None = None
    how: ProposalHow | None = None
