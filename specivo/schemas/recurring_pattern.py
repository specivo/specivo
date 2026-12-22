"""Pydantic schemas for RecurringPattern create/update.

These mirror the ``RecurringPattern`` ORM columns. They are deliberately
permissive about the recurrence rule itself: rule *coherence* is validated in
:class:`~specivo.services.recurring_pattern_service.RecurringPatternService` by
building a :class:`~specivo.services.recurrence.RecurrenceSpec` and expanding a
tiny window (the engine raises ``ValueError`` on an incoherent rule, which the
service converts into a ``ValidationError``).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator

from specivo.schemas.common import MAX_HOURS

_FREQ = Literal["daily", "weekly", "monthly", "yearly"]
_ANCHOR = Literal["fixed", "flexible"]
_BASE_STRATEGY = Literal["scheduled", "completion"]
_WORKING_DAY_ADJUSTMENT = Literal["none", "nearest", "next", "previous"]

# Cache the IANA timezone set once (the call walks the tz database on disk).
_AVAILABLE_TIMEZONES = available_timezones()


def _validate_timezone(value: str) -> str:
    """Reject non-IANA timezone names early (mirrors the engine's ZoneInfo use)."""
    if value not in _AVAILABLE_TIMEZONES:
        raise ValueError(f"Unknown IANA timezone: {value!r}")
    return value


class RecurringPatternCreate(BaseModel):
    """Payload for creating a recurring pattern.

    ``project`` and ``author`` are passed separately to the service (they are
    not part of this payload). Everything else maps 1:1 to ORM columns.
    """

    name: str = Field(min_length=1, max_length=255)
    enabled: bool = True

    # --- Issue template ---
    template_tracker_id: int
    template_status_id: int | None = None
    template_priority_id: int | None = None
    template_category_id: int | None = None
    template_assigned_to_id: int | None = None
    template_fixed_version_id: int | None = None
    template_sprint_id: int | None = None
    template_subject: str = Field(min_length=1, max_length=1024)
    template_description: str | None = None
    template_estimated_hours: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    template_metadata: dict = Field(default_factory=dict)
    # None takes the template tracker's private_by_default.
    is_private: bool | None = None

    # --- Recurrence rule (RFC 5545 subset) ---
    freq: _FREQ
    rrule_interval: int = Field(default=1, ge=1)
    byday: list[str] | None = None
    bymonthday: list[int] | None = None
    bymonth: list[int] | None = None
    bysetpos: list[int] | None = None
    rrule_count: int | None = Field(default=None, ge=1)
    until: datetime | None = None
    rrule_raw: str | None = None

    # --- Tracker-style extensions ---
    anchor_mode: _ANCHOR = "fixed"
    base_date_strategy: _BASE_STRATEGY = "scheduled"
    dtstart: datetime
    timezone: str = "UTC"
    working_day_adjustment: _WORKING_DAY_ADJUSTMENT = "none"
    working_days: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5])
    holiday_calendar: list[str] | None = None
    creation_lead_time_days: int = Field(default=30, ge=1)

    # --- Carry-over / reset / rotation ---
    carry_over: dict = Field(default_factory=dict)
    reset_checklist: bool = True
    assignee_rotation: dict | None = None
    start_offset_days: int | None = None
    due_offset_days: int | None = None

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        return _validate_timezone(value)


class RecurringPatternUpdate(BaseModel):
    """Partial update for a recurring pattern (PATCH semantics).

    Every content field is optional. ``None`` means "leave unchanged" for
    scalar fields; to clear a nullable field, callers should use the dedicated
    edit-scope methods or set it explicitly through a future field-mask. For
    0.2.0 a plain update touches only the fields that are provided (non-None).

    ``lock_version`` is REQUIRED for optimistic locking (mirrors
    :class:`~specivo.schemas.issue.IssueUpdate`): the server rejects updates
    whose submitted version does not match the current DB value with a 409
    Conflict so two concurrent edits cannot silently lost-update each other.
    """

    lock_version: int

    name: str | None = Field(default=None, min_length=1, max_length=255)
    enabled: bool | None = None

    template_tracker_id: int | None = None
    template_status_id: int | None = None
    template_priority_id: int | None = None
    template_category_id: int | None = None
    template_assigned_to_id: int | None = None
    template_fixed_version_id: int | None = None
    template_sprint_id: int | None = None
    template_subject: str | None = Field(default=None, min_length=1, max_length=1024)
    template_description: str | None = None
    template_estimated_hours: Decimal | None = Field(default=None, ge=0, le=MAX_HOURS)
    template_metadata: dict | None = None
    is_private: bool | None = None

    freq: _FREQ | None = None
    rrule_interval: int | None = Field(default=None, ge=1)
    byday: list[str] | None = None
    bymonthday: list[int] | None = None
    bymonth: list[int] | None = None
    bysetpos: list[int] | None = None
    rrule_count: int | None = Field(default=None, ge=1)
    until: datetime | None = None
    rrule_raw: str | None = None

    anchor_mode: _ANCHOR | None = None
    base_date_strategy: _BASE_STRATEGY | None = None
    dtstart: datetime | None = None
    timezone: str | None = None
    working_day_adjustment: _WORKING_DAY_ADJUSTMENT | None = None
    working_days: list[int] | None = None
    holiday_calendar: list[str] | None = None
    creation_lead_time_days: int | None = Field(default=None, ge=1)

    carry_over: dict | None = None
    reset_checklist: bool | None = None
    assignee_rotation: dict | None = None
    start_offset_days: int | None = None
    due_offset_days: int | None = None

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_timezone(value)


class RecurringPatternOut(BaseModel):
    """Full representation of a recurring pattern.

    ``project_key`` is derived in the router (mirroring ``VersionOut``); every
    other field maps 1:1 to an ORM column, so the response builder constructs
    this with ``model_validate(pattern)`` after setting ``project_key``.
    """

    model_config = {"from_attributes": True}

    id: int
    project_key: str
    name: str
    enabled: bool
    #: Who generated issues are written as; generation stops while they may not add issues.
    author_id: int
    #: Who saved the pattern last; an agent working for a person other than the author is checked for its person too.
    last_written_by_id: int | None

    anchor_mode: str
    base_date_strategy: str

    # --- Recurrence rule ---
    freq: str
    rrule_interval: int
    byday: list[str] | None
    bymonthday: list[int] | None
    bymonth: list[int] | None
    bysetpos: list[int] | None
    rrule_count: int | None
    until: datetime | None
    rrule_raw: str | None
    dtstart: datetime
    timezone: str

    # --- Working-day handling ---
    working_day_adjustment: str
    working_days: list[int]
    holiday_calendar: list[str] | None
    creation_lead_time_days: int

    # --- Issue template ---
    template_tracker_id: int
    template_status_id: int | None
    template_priority_id: int | None
    template_category_id: int | None
    template_assigned_to_id: int | None
    template_fixed_version_id: int | None
    template_sprint_id: int | None
    template_subject: str
    template_description: str | None
    template_estimated_hours: Decimal | None
    template_metadata: dict
    is_private: bool

    # --- Carry-over / reset / rotation ---
    carry_over: dict
    reset_checklist: bool
    assignee_rotation: dict | None
    rotation_index: int
    start_offset_days: int | None
    due_offset_days: int | None

    # --- Bookkeeping ---
    last_run_at: datetime | None
    # The latest occurrence generated, only for a caller who may see its issue (else null, as before any run).
    last_generated_occurrence_at: datetime | None
    created_at: datetime
    updated_at: datetime
    lock_version: int


class RecurrenceExceptionOut(BaseModel):
    """A skip / override exception attached to a recurring pattern.

    ``materialized_issue_id`` is the occurrence's generated issue, kept and
    seen by the caller; None when there is none, it was removed, or the
    caller may not see it.
    """

    model_config = {"from_attributes": True}

    id: int
    occurrence_at: datetime
    kind: str
    override_payload: dict | None
    reason: str | None = None
    missing_permission: str | None = None
    materialized_issue_id: int | None

    @classmethod
    def of(cls, exception: Any, issue_id: int | None) -> RecurrenceExceptionOut:
        """The exception row as returned to a caller, with the issue id they may see (or None)."""
        return cls.model_validate(exception).model_copy(update={"materialized_issue_id": issue_id})


class SkippedOccurrenceOut(BaseModel):
    """A skipped occurrence and why it was skipped.

    ``reason`` is None for a skip a person or agent saved. A skip the generator
    recorded holds the refusal code: the pattern's author is not active
    (``author_inactive``) or lacks a permission (``author_not_permitted``), or
    the person a pattern's agent author works for was refused
    (``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``), or that
    agent now works for another person than when it saved the pattern
    (``on_behalf_of_reassigned``); the same for the agent that saved it last,
    when it is not the author: ``last_writer_not_permitted``,
    ``last_writer_inactive``, ``last_writer_reassigned``. With a ``*_not_permitted`` code,
    ``missing_permission`` names what was lacking
    (``add_issues`` or ``set_issues_private``; None when unknown).
    If the workflow refuses the template status, the reason is
    ``template_status_not_allowed`` with no missing permission.
    A caller who may not manage recurring tasks sees ``generator`` and None instead.
    """

    model_config = {"from_attributes": True}

    occurrence_at: datetime
    reason: str | None
    missing_permission: str | None


class OccurrencePreview(BaseModel):
    """Upcoming occurrences (tz-aware UTC instants) and the pattern's latest skips."""

    occurrences: list[datetime]
    count: int
    skipped: list[SkippedOccurrenceOut] = Field(
        default_factory=list,
        description="The newest skipped occurrences of the pattern (at most 20), newest first.",
    )


class SkipOccurrenceRequest(BaseModel):
    """Body for the skip endpoint — the scheduled occurrence to drop (EXDATE)."""

    occurrence_at: datetime


class OccurrenceOverride(BaseModel):
    """The fields one occurrence may change; anything else is refused (422).

    Each field follows the issue rules: ``subject`` as on an issue (1-1024
    characters, not blank, never null), ``estimated_hours`` not negative (and
    no larger than an issue stores). The service checks the rest when the
    override is saved: ``description`` length, ``priority_id`` (an active
    priority), ``assigned_to_id`` (someone the caller may assign) and
    ``metadata`` (the project's metadata schemas). Only the fields sent are
    stored; a field is sent with a value or left out (null is refused), so an
    override means the same for an occurrence already generated (applied at
    once through the issue update) and for one generated later.
    """

    model_config = ConfigDict(extra="forbid")

    subject: str | None = Field(None, min_length=1, max_length=1024)
    description: str | None = None
    assigned_to_id: int | None = None
    priority_id: int | None = None
    estimated_hours: Decimal | None = Field(None, ge=0, le=MAX_HOURS)
    metadata: dict[str, Any] | None = None

    @field_validator("subject", "description", "assigned_to_id", "priority_id", "estimated_hours", "metadata")
    @classmethod
    def _not_null(cls, v: Any) -> Any:
        """Refuse an explicit null: leave the field out to keep the template's value."""
        if v is None:
            raise ValueError("must not be null; leave the field out instead")
        return v

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, v: str) -> str:
        """Trim the subject and refuse a blank one, as on an issue."""
        v = v.strip()
        if not v:
            raise ValueError("subject must not be empty or whitespace only")
        return v

    def stored(self) -> dict[str, Any]:
        """The payload as stored on the exception row: the fields sent, JSON-ready."""
        return self.model_dump(mode="json", exclude_unset=True)


class OverrideOccurrenceRequest(BaseModel):
    """Body for the override endpoint — per-occurrence field overrides."""

    occurrence_at: datetime
    payload: OccurrenceOverride = Field(default_factory=OccurrenceOverride)


class TakeOverRequest(BaseModel):
    """Body for the take-over endpoint: the pattern's ``lock_version`` the caller last read."""

    lock_version: int


class SplitFromRequest(BaseModel):
    """Body for the this-and-future split endpoint.

    ``occurrence_at`` is the boundary: the old series is terminated just before
    it and ``new_pattern`` becomes a fresh series anchored at the boundary. The
    service overrides ``new_pattern.dtstart`` with ``occurrence_at``, so the
    ``dtstart`` supplied here is a placeholder (kept required to reuse the
    ``RecurringPatternCreate`` shape ``split_from`` expects).
    """

    occurrence_at: datetime
    new_pattern: RecurringPatternCreate
