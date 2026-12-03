"""Request and response schemas of meetings, their participants, links and external participants.

Times: ``starts_at`` and ``ends_at`` are read with their offset; a value
without one is local time in the meeting's ``timezone`` (the one sent with
it, else the meeting's). They are always returned in UTC with ``timezone``
beside them, so 10:00 in ``Asia/Bangkok`` reads back as 03:00Z.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self
from urllib.parse import urlsplit
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.models.meeting import (
    EXTERNAL_EMAIL_MAX,
    EXTERNAL_NAME_MAX,
    EXTERNAL_ORGANISATION_MAX,
    LOCATION_MAX,
    MEDIA_URL_MAX,
    TITLE_MAX,
)
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.media_probe import MediaProbeOut, Playable, ProbeStatus

MeetingStatus = Literal["scheduled", "held", "cancelled"]
TranscriptStatus = Literal["none", "imported", "verified"]
MeetingVisibility = Literal["project", "participants"]
ParticipantRole = Literal["organizer", "attendee"]

#: The most participants one meeting takes in one request.
MAX_PARTICIPANTS = 200
#: How far passage times may be shifted against the media file (``media_offset_ms``), either way: a day.
MEDIA_OFFSET_MAX_MS = 86_400_000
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


def check_media_url(value: str | None) -> str | None:
    """An absolute ``http`` or ``https`` link with a host, without spaces or control characters; blank is None."""
    value = _clean(value)
    if value is None:
        return None
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("media_url must be an http or https link")
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ValueError("media_url must not contain spaces or control characters")
    return value


class _MeetingFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("media_url", check_fields=False)
    @classmethod
    def _check_media_url(cls, value: str | None) -> str | None:
        return check_media_url(value)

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
    media_url: str | None = Field(
        default=None,
        max_length=MEDIA_URL_MAX,
        description="A link to the recording kept elsewhere (http or https), shown as 'Open recording'",
    )
    media_offset_ms: int | None = Field(
        default=None,
        ge=-MEDIA_OFFSET_MAX_MS,
        le=MEDIA_OFFSET_MAX_MS,
        description="Where passage time 0 falls in the recording, in milliseconds",
    )

    @field_validator("title")
    @classmethod
    def _title_not_blank(cls, value: str) -> str:
        if not value:
            raise ValueError("The title must not be empty")
        return value


class MeetingUpdate(_MeetingFields):
    """``PATCH /projects/{key}/meetings/{n}/``: only the fields sent change; ``lock_version`` is required.

    ``null`` clears an optional field (``ends_at``, ``location``, version,
    sprint, agenda, notes, ``media_url``, ``media_offset_ms``); ``title``, ``starts_at``, ``timezone``,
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
    media_url: str | None = Field(
        default=None,
        max_length=MEDIA_URL_MAX,
        description="A link to the recording kept elsewhere (http or https), shown as 'Open recording'",
    )
    media_offset_ms: int | None = Field(
        default=None,
        ge=-MEDIA_OFFSET_MAX_MS,
        le=MEDIA_OFFSET_MAX_MS,
        description="Where passage time 0 falls in the recording, in milliseconds",
    )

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


class MediaWarningOut(BaseModel):
    """A mismatch between the transcript and the recording; informational, it blocks nothing."""

    code: Literal["transcript_longer_than_media", "transcript_much_shorter_than_media"]
    message: str
    transcript_end_ms: int = Field(description="Where the transcript ends, in recording time (offset applied)")
    media_duration_ms: int


ConversionStatus = Literal["pending", "converting", "ready", "failed", "unavailable"]


class MeetingMediaOriginalOut(BaseModel):
    """The uploaded file while it is kept besides (or before) its audio copy.

    Shown to instance administrators and the project's administrators only,
    and served as a download, never played: the upload may carry exploits for
    media decoders and personal metadata (location, device, owner).
    """

    attachment_id: int
    url: str
    filename: str
    content_type: str
    filesize: int
    purge_at: datetime | None = Field(
        default=None,
        description="When it is deleted (its conversion plus the project's delay); null until converted",
    )


class MeetingMediaOut(BaseModel):
    """A meeting's recording; played from ``url`` (the attachment download, with HTTP range requests).

    While conversion is on (the default), every upload is converted to an
    audio-only Opus copy, and only that copy is played: ``url`` is null while
    ``conversion_status`` is ``pending`` or ``converting`` ("processing"), and
    after a ``failed`` conversion, and while no converter is there
    (``unavailable``, with the reason in ``conversion_error``). Only while an
    administrator has turned conversion off is the upload itself played. The upload is deleted a set time after its
    conversion (``original``, ``original_purged_at``); video recordings keep
    only their sound then.

    Its technical metadata, read with ffprobe after each upload, describes the
    upload: ``probe_status`` is ``pending`` until then, ``unavailable`` where
    ffprobe is not installed, and ``failed`` (with ``probe_error``) for a file
    it could not read.
    """

    attachment_id: int | None = Field(default=None, description="The file played; null while there is none yet")
    url: str | None = Field(default=None, description="Where the file played is served; null while processing")
    filename: str = Field(description="The name of the file played, else of the upload")
    content_type: str | None = None
    filesize: int | None = None
    uploaded_at: datetime
    conversion_status: ConversionStatus | None = Field(
        default=None, description="pending, converting, ready, failed or unavailable; null when not converted"
    )
    conversion_error: str | None = Field(default=None, description="Why the conversion failed or is unavailable")
    converted_at: datetime | None = None
    original: MeetingMediaOriginalOut | None = Field(
        default=None, description="The upload, for administrators, while it is kept and not the file played"
    )
    original_purged_at: datetime | None = Field(default=None, description="When the upload was deleted")
    probe_status: ProbeStatus | None = Field(default=None, description="pending, ok, failed or unavailable")
    probe_error: str | None = Field(default=None, description="Why the probe failed or is unavailable")
    duration_ms: int | None = Field(default=None, description="The recording's duration, as read from the file")
    playable: Playable = Field(
        default="unknown", description="Whether current browsers play it (a fixed list of containers and codecs)"
    )
    unplayable_reason: str | None = Field(default=None, description="Why it is not playable, when playable is no")
    probe: MediaProbeOut | None = Field(default=None, description="Container, streams and codecs, when probed")
    warnings: list[MediaWarningOut] = Field(default_factory=list)
    suggested_starts_at: datetime | None = Field(
        default=None,
        description="When the file says it was recorded, if that differs from the meeting's start; never applied",
    )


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
    media: MeetingMediaOut | None = Field(default=None, description="The uploaded recording, when there is one")
    media_url: str | None = None
    media_offset_ms: int | None = None
    media_deleted_at: datetime | None = Field(
        default=None, description="When the recording file was last deleted (by hand or by retention); text stays"
    )
    media_deleted_by: ParticipantUserOut | None = Field(default=None, description="Who deleted it; empty for retention")
    participants: list[ParticipantOut]
    links: list[MeetingLinkOut] | None = None
    lock_version: int
    created_at: datetime
    updated_at: datetime


class MeetingListResponse(PaginatedResponse[MeetingOut]):
    """A page of meetings, and the bytes of the recordings of every meeting the caller may open in the project."""

    media_bytes: int = Field(
        default=0,
        description=(
            "Total size of the uploaded recordings of the project's meetings you may open (all filters aside); "
            "an administrator sees the project's total"
        ),
    )


class MeetingMediaSettingsOut(BaseModel):
    """The instance's meeting media conversion settings, and whether conversion actually runs."""

    conversion: Literal["audio", "off"] = Field(
        description="audio: every recording is converted to an audio-only Opus copy, and only that is played; "
        "off: uploads are played as they are"
    )
    original_retention_hours: int = Field(
        description="Default hours after conversion that an upload is deleted (projects may override); 0: at once"
    )
    status: Literal["converting", "unavailable", "off"] = Field(
        description="converting: a media worker with ffmpeg reported; unavailable: none did (new recordings "
        "do not play until one does); off: conversion is turned off"
    )
    unavailable_reason: Literal["no_media_worker", "ffmpeg_not_found"] | None = None
    ffmpeg_version: str | None = None
    reported_at: datetime | None = Field(default=None, description="When the media worker last reported")


class MeetingMediaSettingsUpdate(BaseModel):
    """A change of the conversion settings; fields left out stay as they are."""

    model_config = ConfigDict(extra="forbid")

    conversion: Literal["audio", "off"] | None = None
    original_retention_hours: int | None = Field(default=None, ge=0, le=87_600)
