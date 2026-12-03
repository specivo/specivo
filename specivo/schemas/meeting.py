"""Request and response schemas of meetings, their participants, links and external participants.

Times: ``starts_at`` and ``ends_at`` are read with their offset; a value
without one is local time in the meeting's ``timezone`` (the one sent with
it, else the meeting's). They are always returned in UTC with ``timezone``
beside them, so 10:00 in ``Asia/Bangkok`` reads back as 03:00Z.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.models.meeting import (
    EXTERNAL_EMAIL_MAX,
    EXTERNAL_NAME_MAX,
    EXTERNAL_ORGANISATION_MAX,
    LOCATION_MAX,
    TITLE_MAX,
)

MeetingStatus = Literal["scheduled", "held", "cancelled"]
TranscriptStatus = Literal["none", "imported", "verified"]
MeetingVisibility = Literal["project", "participants"]
ParticipantRole = Literal["organizer", "attendee"]

#: The most participants one meeting takes in one request.
MAX_PARTICIPANTS = 200
#: The longest agenda or notes text, in characters.
TEXT_MAX = 100_000

_TIMEZONES = available_timezones()


def check_timezone(value: str) -> str:
    """An IANA zone name (``Asia/Bangkok``), else ``ValueError``."""
    value = value.strip()
    if value not in _TIMEZONES:
        raise ValueError(f"Unknown IANA time zone: {value!r}")
    return value


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class ParticipantIn(BaseModel):
    """One participant: a user by id, an existing external participant by id, or an external one by name.

    A name is matched to the project's external participants ignoring case
    and reused; an unknown name creates one.
    """

    model_config = ConfigDict(extra="forbid")

    user_id: int | None = Field(default=None, gt=0)
    external_participant_id: int | None = Field(default=None, gt=0)
    external_name: str | None = Field(default=None, max_length=EXTERNAL_NAME_MAX)
    role: ParticipantRole = "attendee"

    @field_validator("external_name")
    @classmethod
    def _strip_name(cls, value: str | None) -> str | None:
        return _clean(value)

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        given = [v for v in (self.user_id, self.external_participant_id, self.external_name) if v is not None]
        if len(given) != 1:
            raise ValueError("Give exactly one of user_id, external_participant_id and external_name")
        return self


class _MeetingFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("timezone", check_fields=False)
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        return None if value is None else check_timezone(value)

    @field_validator("title", "location", check_fields=False)
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return None if value is None else value.strip()


class MeetingCreate(_MeetingFields):
    """``POST /projects/{key}/meetings/``."""

    title: str = Field(min_length=1, max_length=TITLE_MAX)
    starts_at: datetime
    ends_at: datetime | None = None
    timezone: str = "UTC"
    location: str | None = Field(default=None, max_length=LOCATION_MAX)
    visibility: MeetingVisibility = "project"
    status: MeetingStatus = "scheduled"
    participants: list[ParticipantIn] = Field(default_factory=list, max_length=MAX_PARTICIPANTS)
    fixed_version_id: int | None = Field(default=None, gt=0)
    sprint_id: int | None = Field(default=None, gt=0)
    agenda: str | None = Field(default=None, max_length=TEXT_MAX)
    notes: str | None = Field(default=None, max_length=TEXT_MAX)

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        if not value:
            raise ValueError("The title must not be empty")
        return value


class MeetingUpdate(_MeetingFields):
    """``PATCH /projects/{key}/meetings/{n}/``: only the fields sent change; ``lock_version`` is required.

    ``null`` clears an optional field (``ends_at``, ``location``, version,
    sprint, agenda, notes); ``title``, ``starts_at``, ``timezone``,
    ``visibility`` and ``status`` cannot be cleared.
    """

    lock_version: int
    title: str | None = Field(default=None, min_length=1, max_length=TITLE_MAX)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    timezone: str | None = None
    location: str | None = Field(default=None, max_length=LOCATION_MAX)
    visibility: MeetingVisibility | None = None
    status: MeetingStatus | None = None
    fixed_version_id: int | None = Field(default=None, gt=0)
    sprint_id: int | None = Field(default=None, gt=0)
    agenda: str | None = Field(default=None, max_length=TEXT_MAX)
    notes: str | None = Field(default=None, max_length=TEXT_MAX)

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        for name in ("title", "starts_at", "timezone", "visibility", "status"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class ParticipantsReplace(BaseModel):
    """``PUT /projects/{key}/meetings/{n}/participants/``: the whole new list."""

    model_config = ConfigDict(extra="forbid")

    participants: list[ParticipantIn] = Field(max_length=MAX_PARTICIPANTS)


class MeetingLinkCreate(BaseModel):
    """``POST /projects/{key}/meetings/{n}/links/``: an issue key (``ACME-12``) or a page (``wiki:ACME/slug``)."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=300)


class ExternalParticipantCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=EXTERNAL_NAME_MAX)
    email: str | None = Field(default=None, max_length=EXTERNAL_EMAIL_MAX)
    organisation: str | None = Field(default=None, max_length=EXTERNAL_ORGANISATION_MAX)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("The name must not be empty")
        return value

    @field_validator("email", "organisation")
    @classmethod
    def _optional(cls, value: str | None) -> str | None:
        return _clean(value)


class ExternalParticipantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=EXTERNAL_NAME_MAX)
    email: str | None = Field(default=None, max_length=EXTERNAL_EMAIL_MAX)
    organisation: str | None = Field(default=None, max_length=EXTERNAL_ORGANISATION_MAX)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            raise ValueError("The name cannot be cleared")
        value = value.strip()
        if not value:
            raise ValueError("The name must not be empty")
        return value

    @field_validator("email", "organisation")
    @classmethod
    def _optional(cls, value: str | None) -> str | None:
        return _clean(value)


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------


class ExternalParticipantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: str | None = None
    organisation: str | None = None


class ParticipantUserOut(BaseModel):
    """A user participant; ``id`` and ``login`` are null ("Someone") for a user the reader may not list."""

    id: int | None
    login: str | None
    name: str


class ParticipantOut(BaseModel):
    id: int
    role: ParticipantRole
    user: ParticipantUserOut | None = None
    external: ExternalParticipantOut | None = None


class MeetingLinkOut(BaseModel):
    """An attached issue or page the reader may see; links to anything else are left out."""

    id: int
    target_type: Literal["issue", "wiki_page"]
    target_ref: str
    target_title: str
    url: str
    origin: str
    created_at: datetime


class MeetingOut(BaseModel):
    id: int
    ref: str
    project_key: str
    number: int
    title: str
    starts_at: datetime
    ends_at: datetime | None
    timezone: str
    location: str | None
    status: MeetingStatus
    transcript_status: TranscriptStatus
    verified_by: ParticipantUserOut | None = Field(default=None, description="Who marked the transcript verified")
    verified_at: datetime | None = None
    transcript_warning_counts: dict[str, int] | None = None
    visibility: MeetingVisibility
    agenda: str | None
    notes: str | None
    summary: str | None
    fixed_version_id: int | None
    sprint_id: int | None
    series_id: int | None
    occurrence_at: datetime | None
    author: ParticipantUserOut | None
    participants: list[ParticipantOut]
    links: list[MeetingLinkOut] | None = None
    lock_version: int
    created_at: datetime
    updated_at: datetime
