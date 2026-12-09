"""Request and response schemas of excerpts: a citable selection of a meeting's passages, in one or more parts.

A part is written ``{"from": 12, "to": 15, "start_offset": 4, "end_offset": 40}``:
passages 12 to 15 (``to`` omitted: passage 12 only), the words from code
point ``start_offset`` of the first passage (omitted: its start) to code
point ``end_offset`` of the last (omitted: its end). Parts may come in any
order; they are stored sorted by time, and parts that overlap or touch are
merged into one.

Writes that cite a meeting (a passage link, an issue from passages, a
decision, an action item) take a **selection**: an existing ``excerpt_id``
of the meeting, or ``parts`` (an excerpt is made on the fly).
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.conversations import api as conversations
from specivo.conversations.schemas.people import ParticipantUserOut


class ExcerptPartIn(BaseModel):
    """One part of a selection; see the module docstring."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    first: int = Field(alias="from", gt=0, description="The first passage (p12 is 12)")
    last: int | None = Field(default=None, alias="to", gt=0, description="The last passage; omitted: the first only")
    start_offset: int | None = Field(default=None, ge=0, description="Where the words begin in the first passage")
    end_offset: int | None = Field(default=None, gt=0, description="Where the words stop in the last passage")

    @model_validator(mode="after")
    def _offsets(self) -> ExcerptPartIn:
        one = self.last is None or self.last == self.first
        both = self.start_offset is not None and self.end_offset is not None
        if one and both and (self.end_offset or 0) <= (self.start_offset or 0):
            raise ValueError("end_offset must be after start_offset")
        return self

    def to_part(self) -> conversations.ExcerptPartIn:
        last = None if self.last == self.first else self.last
        return conversations.ExcerptPartIn(self.first, last, self.start_offset, self.end_offset)


Parts = list[ExcerptPartIn]


class SelectionIn(BaseModel):
    """A selection of a meeting's passages: an existing ``excerpt_id``, or ``parts`` to make one of."""

    model_config = ConfigDict(extra="forbid")

    excerpt_id: int | None = Field(default=None, gt=0)
    parts: Parts | None = Field(default=None, min_length=1, max_length=conversations.EXCERPT_MAX_PARTS)

    #: Whether the write may also name no selection at all (an action item of the whole meeting).
    optional_selection: ClassVar[bool] = False

    @model_validator(mode="after")
    def _one_selection(self) -> SelectionIn:
        given = (self.excerpt_id is not None) + (self.parts is not None)
        if given > 1:
            raise ValueError("Give excerpt_id or parts, not both")
        if given == 0 and not self.optional_selection:
            raise ValueError("Give excerpt_id or parts")
        return self

    @property
    def has_selection(self) -> bool:
        return self.excerpt_id is not None or self.parts is not None

    def part_list(self) -> list[conversations.ExcerptPartIn] | None:
        return [p.to_part() for p in self.parts] if self.parts is not None else None


def _title(value: str | None) -> str | None:
    if value is None:
        return None
    clean = " ".join(value.split())
    return clean or None


class ExcerptCreate(BaseModel):
    """``POST /projects/{key}/meetings/{n}/excerpts/``: an excerpt of *parts*, with an optional title."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=conversations.EXCERPT_TITLE_MAX)
    parts: Parts = Field(min_length=1, max_length=conversations.EXCERPT_MAX_PARTS)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        return _title(value)

    def part_list(self) -> list[conversations.ExcerptPartIn]:
        return [p.to_part() for p in self.parts]


class ExcerptUpdate(BaseModel):
    """``PATCH .../excerpts/{id}/``: a new title (``null`` clears it) and/or all its parts, replaced."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=conversations.EXCERPT_TITLE_MAX)
    parts: Parts | None = Field(default=None, min_length=1, max_length=conversations.EXCERPT_MAX_PARTS)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        return _title(value)

    @model_validator(mode="after")
    def _parts_not_cleared(self) -> ExcerptUpdate:
        if "parts" in self.model_fields_set and self.parts is None:
            raise ValueError("parts cannot be cleared; delete the excerpt instead")
        return self

    def part_list(self) -> list[conversations.ExcerptPartIn] | None:
        return [p.to_part() for p in self.parts] if self.parts is not None else None


class ExcerptPartOut(BaseModel):
    """One stored part: passages ``from`` to ``to`` (null: one passage), offsets as stored.

    Of one passage, ``start_offset`` and ``end_offset`` are both set (a span)
    or both null (all of it); of a range, each is null for the whole passage
    at that end. ``span_dropped_at``: when a transcript edit, split or merge
    gave up an offset of the part.
    """

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    first: int = Field(alias="from")
    last: int | None = Field(default=None, alias="to")
    start_offset: int | None = None
    end_offset: int | None = None
    span_dropped_at: datetime | None = None

    @classmethod
    def of(cls, part: conversations.ExcerptPartRef) -> ExcerptPartOut:
        return cls(
            first=part.number,
            last=part.end_number,
            start_offset=part.span_start,
            end_offset=part.span_end,
            span_dropped_at=part.span_dropped_at,
        )


def parts_out(ref: conversations.ExcerptRef) -> list[ExcerptPartOut]:
    return [ExcerptPartOut.of(part) for part in ref.parts]


def parts_text(parts: list[ExcerptPartOut]) -> str:
    """``p12-p15, p31``: the parts as an agent or a log line names them."""
    return ", ".join(f"p{p.first}" + (f"-p{p.last}" if p.last is not None else "") for p in parts)


class ExcerptOut(BaseModel):
    """An excerpt of a meeting the reader may open: its parts in time order and who made it."""

    id: int
    title: str | None
    parts: list[ExcerptPartOut]
    origin: str
    created_by: ParticipantUserOut | None = None
    on_behalf_of: ParticipantUserOut | None = None
    via_api_key: bool = False
    created_at: datetime
    updated_at: datetime
