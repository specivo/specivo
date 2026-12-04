"""Request and response schemas of passage links, issues created from a passage, and meeting quotes."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from specivo.schemas.meeting import ParticipantUserOut

LinkType = Literal["discussed", "created_from", "action_for"]
TargetType = Literal["issue", "wiki_page"]


class PassageLinkCreate(BaseModel):
    """``POST /{n}/passages/{number}/links/``: link the passage (or a range, or a span) to an issue or a page.

    ``target`` is an issue key (``ACME-12``) or a page (``wiki:ACME/slug``).
    ``end_number`` makes a range from this passage to that later one of the
    same meeting. ``span_start`` and ``span_end`` are code points, as a
    split's ``at``: without a range, both or neither, a span inside this
    passage; with a range, each on its own, where the words begin in this
    passage and where they stop in the last one (omitted: the whole passage
    at that end).
    """

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=300)
    link_type: Literal["discussed", "action_for"] = "discussed"
    end_number: int | None = Field(default=None, gt=0)
    span_start: int | None = Field(default=None, ge=0)
    span_end: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _shape(self) -> PassageLinkCreate:
        if self.end_number is not None:
            return self  # a range: each offset is in its own passage (checked against the texts)
        if (self.span_start is None) != (self.span_end is None):
            raise ValueError("Give both span_start and span_end, or neither")
        if self.span_start is not None and self.span_end is not None and self.span_end <= self.span_start:
            raise ValueError("span_end must be after span_start")
        return self


class PassageIssueCreate(BaseModel):
    """``POST /{n}/passages/{number}/issue/``: create an issue from the passage.

    ``project_key`` defaults to the meeting's project. ``copy_quote`` copies
    the passage text into the description (the issue's readers then see it,
    whoever they are); it defaults to true only for a meeting open to its
    project and an issue in that same project, false otherwise.
    """

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=1024)
    tracker_id: int = Field(gt=0)
    project_key: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=100_000)
    assigned_to_id: int | None = Field(default=None, gt=0)
    priority_id: int | None = Field(default=None, gt=0)
    end_number: int | None = Field(default=None, gt=0)
    copy_quote: bool | None = None


class LinkProvenanceOut(BaseModel):
    """Who or what made a passage link and for whom, as the reader may see the people.

    ``origin``: ``person``, ``agent``, ``rule``, ``llm``, ...; ``detail``: the
    rule (``issue_key``) or model. ``acting``: ``on_behalf_of``,
    ``autonomous``, ``unknown`` or ``not_applicable``. ``confirmation``:
    ``explicit``, ``unconfirmed``, ``confirmed``, ``agent_confirmed`` or
    ``rejected``. People the reader may not list show as "Someone".
    """

    origin: str
    detail: str | None
    acting: str
    confirmation: str
    created_by: ParticipantUserOut | None
    on_behalf_of: ParticipantUserOut | None
    via_api_key: bool
    confirmed_by: ParticipantUserOut | None
    created_at: datetime


class PassageLinkOut(BaseModel):
    """A passage link whose target the reader may see; links to anything else are left out."""

    id: int
    passage_number: int
    end_number: int | None
    #: Code points: of one passage, its span (both or neither); of a range, where the words begin in the first
    #: passage and stop in the last (each None for the whole passage at that end).
    span_start: int | None
    span_end: int | None
    #: When a transcript edit, split or merge gave up the span: the link fell back to the whole passage (or, after
    #: a merge, to the words of its passage in the merged one).
    span_dropped_at: datetime | None = None
    link_type: LinkType
    target_type: TargetType
    target_ref: str
    target_title: str
    url: str
    provenance: LinkProvenanceOut


class PassageIssueOut(BaseModel):
    """The issue created from a passage, and the ``created_from`` link."""

    issue_id: int
    issue_ref: str
    url: str
    quote_copied: bool
    link: PassageLinkOut


class MeetingQuoteOut(BaseModel):
    """One quote of a meeting on a linked issue or page; only for a reader who may open the meeting.

    ``text`` is the span, the passage or the range joined (from its start
    offset in the first passage to its end offset in the last), cut to 600
    characters (``truncated``); redacted words show as the placeholder.
    ``start_ms`` is the time of the first passage. ``verified`` is whether
    the meeting's transcript is marked verified.
    """

    link_id: int
    link_type: LinkType
    meeting_ref: str
    meeting_title: str
    meeting_starts_at: datetime
    passage_number: int
    end_number: int | None
    anchor: str
    speaker: str | None
    start_ms: int | None
    text: str
    truncated: bool
    verified: bool
    provenance: LinkProvenanceOut
