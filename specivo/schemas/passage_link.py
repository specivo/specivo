"""Request and response schemas of passage links, issues created from passages, and meeting quotes."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from specivo.schemas.excerpt import ExcerptPartOut, SelectionIn
from specivo.schemas.meeting import ParticipantUserOut

LinkType = Literal["discussed", "created_from", "action_for"]
TargetType = Literal["issue", "wiki_page"]


class PassageLinkCreate(SelectionIn):
    """``POST /{n}/passage-links/``: link a selection of the meeting's passages to an issue or a page.

    ``target`` is an issue key (``ACME-12``) or a page (``wiki:ACME/slug``).
    The selection is an ``excerpt_id`` of the meeting or ``parts``
    (``specivo.schemas.excerpt``).
    """

    target: str = Field(min_length=1, max_length=300)
    link_type: Literal["discussed", "action_for"] = "discussed"


class PassageIssueCreate(SelectionIn):
    """``POST /{n}/excerpt-issue/``: create an issue from a selection of the meeting's passages.

    ``project_key`` defaults to the meeting's project. ``copy_quote`` copies
    the quoted words into the description (the issue's readers then see
    them, whoever they are); it defaults to true only for a meeting open to
    its project and an issue in that same project, false otherwise.
    """

    subject: str = Field(min_length=1, max_length=1024)
    tracker_id: int = Field(gt=0)
    project_key: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=100_000)
    assigned_to_id: int | None = Field(default=None, gt=0)
    priority_id: int | None = Field(default=None, gt=0)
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
    excerpt_id: int
    #: The excerpt's parts in time order (see ``ExcerptPartOut``).
    parts: list[ExcerptPartOut]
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


class QuotePassageOut(BaseModel):
    """One passage of a quoted part: its words (the part's offsets applied), who said them and when."""

    number: int
    speaker: str | None
    start_ms: int | None
    text: str


class QuotePartOut(BaseModel):
    """One part of a quote: passages ``from`` to ``to`` (null: one passage), in reading order."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    first: int = Field(alias="from")
    last: int | None = Field(default=None, alias="to")
    passages: list[QuotePassageOut]


class MeetingQuoteOut(BaseModel):
    """One quote of a meeting on a linked issue or page; only for a reader who may open the meeting.

    The quote is the link's excerpt: ``parts`` in time order, each with its
    passages (speaker and time per passage); a reader shows a gap marker
    between parts. ``text`` is all of it in one string (passages joined with a
    space, parts with `` … ``). The words are cut to 600 characters over all
    parts (``truncated``); redacted words show as the placeholder.
    ``passage_number``, ``speaker`` and ``start_ms`` are of the first passage;
    ``anchor`` points at it. ``verified`` is whether the meeting's transcript
    is marked verified.
    """

    link_id: int
    link_type: LinkType
    excerpt_id: int
    meeting_ref: str
    meeting_title: str
    meeting_starts_at: datetime
    passage_number: int
    anchor: str
    speaker: str | None
    start_ms: int | None
    parts: list[QuotePartOut]
    text: str
    truncated: bool
    verified: bool
    provenance: LinkProvenanceOut
