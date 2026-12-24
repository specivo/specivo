"""Request and response schemas of meeting series, their occurrences and the agenda of a meeting.

Times: ``dtstart`` is read with its offset; a value without one is wall-clock
time in the series' ``timezone``. The rule repeats at that wall-clock time,
so a weekly 10:00 in ``Europe/Berlin`` is 09:00Z in winter and 08:00Z in
summer. Times are always returned in UTC with ``timezone`` beside them.

The rule (``recurrence``) is the subset of RFC 5545 the recurrence engine
expands (``specivo.services.recurrence``): ``freq``, ``interval``,
``byday`` (``MO``, ``1MO``, ``-1FR``), ``bymonthday``, ``bymonth``,
``bysetpos``, and at most one of ``count`` and ``until``. Whether it is
coherent is the engine's answer: an incoherent rule is 422 with its message.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.models.meeting import LOCATION_MAX, TITLE_MAX
from specivo.models.meeting_series import DURATION_MAX_MINUTES, NAME_MAX
from specivo.schemas.meeting import (
    MAX_PARTICIPANTS,
    MeetingStatus,
    MeetingVisibility,
    ParticipantOut,
    ParticipantRole,
    ParticipantUserOut,
    check_meeting_year,
    check_timezone,
)

Freq = Literal["daily", "weekly", "monthly", "yearly"]

#: The most standing topics one series has.
MAX_TOPICS = 100
#: The longest window of occurrences one request expands, in days.
MAX_WINDOW_DAYS = 366
#: The window of occurrences a request without ``to`` expands, in days.
DEFAULT_WINDOW_DAYS = 90


class SeriesRecurrence(BaseModel):
    """The rule of a series, in the shape ``recurrence.spec_from_mapping`` accepts (without anchor and zone)."""

    model_config = ConfigDict(extra="forbid")

    freq: Freq
    interval: int = Field(default=1, ge=1, le=1000)
    byday: list[str] | None = Field(default=None, max_length=50)
    bymonthday: list[int] | None = Field(default=None, max_length=62)
    bymonth: list[int] | None = Field(default=None, max_length=12)
    bysetpos: list[int] | None = Field(default=None, max_length=366)
    count: int | None = Field(default=None, ge=1, le=10_000)
    until: datetime | None = Field(
        default=None, description="The last instant an occurrence may start; without an offset, local time"
    )

    @field_validator("byday")
    @classmethod
    def _upper(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else [token.strip().upper() for token in value]

    @model_validator(mode="after")
    def _one_end(self) -> Self:
        if self.count is not None and self.until is not None:
            raise ValueError("Give count or until, not both")
        return self


class SeriesRecurrenceIn(SeriesRecurrence):
    """The rule as a request sends it: ``until`` must fall in the years a meeting may have.

    Only requests check the year; a rule read back from a stored series (``SeriesRecurrence``) is not
    refused, so an old row never breaks a read.
    """

    @model_validator(mode="before")
    @classmethod
    def _from_rule(cls, data: object) -> object:
        """A plain ``SeriesRecurrence`` (as code builds one) is read by its fields, so the checks run on it too."""
        return data.model_dump() if isinstance(data, SeriesRecurrence) and not isinstance(data, cls) else data

    @field_validator("until")
    @classmethod
    def _until_year(cls, value: datetime | None) -> datetime | None:
        return check_meeting_year(value)


class SeriesParticipantIn(BaseModel):
    """A default participant: a user or an existing external participant of the project, by id."""

    model_config = ConfigDict(extra="forbid")

    user_id: int | None = Field(default=None, gt=0)
    external_participant_id: int | None = Field(default=None, gt=0)
    role: ParticipantRole = "attendee"

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.user_id is None) == (self.external_participant_id is None):
            raise ValueError("Give exactly one of user_id and external_participant_id")
        return self


class _SeriesFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("dtstart", check_fields=False)
    @classmethod
    def _dtstart_year(cls, value: datetime | None) -> datetime | None:
        return check_meeting_year(value)

    @field_validator("timezone", check_fields=False)
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        return None if value is None else check_timezone(value)

    @field_validator("name", "title", "location", check_fields=False)
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return None if value is None else value.strip()

    @field_validator("topics", check_fields=False)
    @classmethod
    def _refs(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else [ref.strip() for ref in value]


class MeetingSeriesCreate(_SeriesFields):
    """``POST /projects/{key}/meeting-series/``."""

    name: str = Field(min_length=1, max_length=NAME_MAX)
    title: str | None = Field(default=None, max_length=TITLE_MAX, description="The meetings' title; the name if empty")
    duration_minutes: int = Field(default=60, ge=1, le=DURATION_MAX_MINUTES)
    location: str | None = Field(default=None, max_length=LOCATION_MAX)
    dtstart: datetime = Field(description="The first occurrence; without an offset, local time in timezone")
    timezone: str = "UTC"
    recurrence: SeriesRecurrenceIn
    enabled: bool = True
    visibility: MeetingVisibility = "project"
    participants: list[SeriesParticipantIn] = Field(default_factory=list, max_length=MAX_PARTICIPANTS)
    topics: list[str] = Field(
        default_factory=list, max_length=MAX_TOPICS, description="Standing topics: issue keys of the project"
    )

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str) -> str:
        if not value:
            raise ValueError("The name must not be empty")
        return value


class MeetingSeriesUpdate(_SeriesFields):
    """``PATCH .../meeting-series/{id}/``: only the fields sent change; ``lock_version`` is required.

    A new rule, anchor, zone or duration changes the occurrences not
    materialised yet; meetings already created keep their own time, title and
    participants. ``participants`` and ``topics`` replace the whole list.
    """

    lock_version: int
    name: str | None = Field(default=None, min_length=1, max_length=NAME_MAX)
    title: str | None = Field(default=None, max_length=TITLE_MAX)
    duration_minutes: int | None = Field(default=None, ge=1, le=DURATION_MAX_MINUTES)
    location: str | None = Field(default=None, max_length=LOCATION_MAX)
    dtstart: datetime | None = None
    timezone: str | None = None
    recurrence: SeriesRecurrenceIn | None = None
    enabled: bool | None = None
    visibility: MeetingVisibility | None = None
    participants: list[SeriesParticipantIn] | None = Field(default=None, max_length=MAX_PARTICIPANTS)
    topics: list[str] | None = Field(default=None, max_length=MAX_TOPICS)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value:
            raise ValueError("The name must not be empty")
        return value

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        for name in (
            "name",
            "duration_minutes",
            "dtstart",
            "timezone",
            "recurrence",
            "enabled",
            "visibility",
            "participants",
            "topics",
        ):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class MaterialiseIn(BaseModel):
    """``POST .../meeting-series/{id}/occurrences/``: prepare (or cancel) one occurrence."""

    model_config = ConfigDict(extra="forbid")

    occurrence_at: datetime = Field(description="The occurrence, as listed (UTC, or with an offset)")
    cancel: bool = Field(default=False, description="Create or mark the occurrence's meeting as cancelled")


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------


class TopicOut(BaseModel):
    """A standing topic the reader may see."""

    issue_ref: str
    subject: str
    url: str
    status: str = Field(default="", description="The issue's status name")
    closed: bool


class MeetingSeriesOut(BaseModel):
    id: int
    project_key: str
    name: str
    title: str
    duration_minutes: int
    location: str | None
    dtstart: datetime
    timezone: str
    recurrence: SeriesRecurrence
    enabled: bool
    visibility: MeetingVisibility
    author: ParticipantUserOut | None
    participants: list[ParticipantOut]
    topics: list[TopicOut] = Field(description="The standing topics the reader may see")
    hidden_topics: int = Field(
        default=0,
        ge=0,
        description="How many more standing topics the series has that the reader may not see (an edit keeps them)",
    )
    next_occurrence_at: datetime | None = Field(
        default=None, description="The next occurrence from now that is not cancelled, within a year"
    )
    off_rule_meetings: list[int] = Field(
        default_factory=list,
        description=(
            "Numbers of the scheduled future meetings of the series (that you may open) whose time and "
            "occurrence the current rule no longer has; they keep their time until someone moves or deletes them"
        ),
    )
    lock_version: int
    created_at: datetime
    updated_at: datetime


class OccurrenceOut(BaseModel):
    """One occurrence of a series: virtual (no meeting yet) or materialised."""

    occurrence_at: datetime = Field(description="The occurrence the rule gave (UTC)")
    starts_at: datetime = Field(description="When it starts: the meeting's own time once materialised")
    ends_at: datetime | None
    materialised: bool
    status: MeetingStatus | None = Field(
        default=None, description="The meeting's status; null for a virtual one and for a meeting you may not open"
    )
    meeting_ref: str | None = Field(default=None, description="The meeting, when there is one you may open")
    meeting_number: int | None = None


class OccurrencesOut(BaseModel):
    series_id: int
    window_from: datetime = Field(serialization_alias="from")
    window_to: datetime = Field(serialization_alias="to")
    items: list[OccurrenceOut]


class AgendaIssueOut(BaseModel):
    issue_ref: str
    subject: str
    url: str
    status: str = Field(default="", description="The issue's status name")


class AgendaActionItemOut(BaseModel):
    """An open action item of an earlier meeting of the series."""

    id: int
    meeting_ref: str
    text: str
    issue_ref: str | None = None


class AgendaOut(BaseModel):
    """The agenda of a meeting before it is held: computed, never stored.

    Every part holds only what the reader (and the person an agent acts for)
    may see.
    """

    series_id: int | None
    occurrence_at: datetime | None = Field(description="The occurrence the agenda is for; null without one")
    meeting_ref: str | None = Field(description="The meeting, once materialised")
    agenda_text: str | None = Field(description="The meeting's own agenda text")
    standing_topics: list[AgendaIssueOut] = Field(description="The series' standing topics that are open")
    action_items: list[AgendaActionItemOut] = Field(
        description="Open action items of earlier meetings of the series (empty until meetings record them)"
    )
    previous_meeting_ref: str | None = Field(
        description="The latest earlier meeting of the series that is not cancelled and that you may open"
    )
    previous_meeting_issues: list[AgendaIssueOut] = Field(description="Open issues attached to that meeting")


class SeriesSpeakerOut(BaseModel):
    """One speaker label the series remembers and who it maps to, as the reader sees them."""

    id: int = Field(description="The memory's id: DELETE .../speakers/{id}/ forgets it")
    label: str = Field(description="The label as first heard; matching ignores case and spacing")
    guest: bool = Field(description="Whether it maps to a guest (an external participant)")
    person: str = Field(description="Who the label is: a user's or a guest's name, or \"Someone\" you may not list")
    user: ParticipantUserOut | None = Field(default=None, description="The user, when it maps to one")


class SeriesSpeakersOut(BaseModel):
    """The series' speaker memory: a label mapped by hand in one meeting is mapped at the next import."""

    series_id: int
    items: list[SeriesSpeakerOut]
