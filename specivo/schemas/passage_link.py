"""Request and response schemas of passage links, issues created from passages, and the quotes of conversations."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from specivo.conversations.schemas.transcript_review import TranscriptChangeOut
from specivo.schemas.excerpt import ExcerptPartOut, SelectionIn
from specivo.schemas.meeting import ParticipantUserOut

LinkType = Literal["discussed", "created_from", "action_for"]
TargetType = Literal["issue", "wiki_page"]
#: ``copied``: the quote's passages are known; ``unknown``: the issue may hold words of any passage of the meeting.
QuoteCopyState = Literal["copied", "unknown"]
#: Why an issue created from passages did not get the quote: not asked for, the meeting has redactions, or the
#: selection has no words left to copy.
QuoteNotCopiedReason = Literal["not_requested", "meeting_has_redactions", "no_words"]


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
    #: Whether the link's issue was created with a copy of the quoted words (``created_from`` links only; null: none).
    quote_copy: QuoteCopyState | None = None


class PassageIssueOut(BaseModel):
    """The issue created from a passage, and the ``created_from`` link.

    ``quote_copied`` is false with ``quote_not_copied_reason``
    ``meeting_has_redactions`` when the meeting has a redaction: then only the
    link (and, in the meeting's project, its anchor) is written, whatever
    ``copy_quote`` asked, so no words of a redacted transcript leave the meeting.
    """

    issue_id: int
    issue_ref: str
    url: str
    quote_copied: bool
    quote_not_copied_reason: QuoteNotCopiedReason | None = None
    link: PassageLinkOut


#: What holds a copy: an issue (``ACME-12``) or a decision (``decision:ACME/3``).
QuoteCopyKind = Literal["issue", "decision"]


class QuoteCopyItemOut(BaseModel):
    """An issue or a decision that holds a copy of words from the meeting, as the reader may see it."""

    kind: QuoteCopyKind
    ref: str
    title: str
    url: str
    #: ``unknown``: made without the quote (an issue from passages or from an action item, a decision from
    #: a selection), before copies were recorded, or before an import or a passage delete: it may hold the words.
    quote_copy: QuoteCopyState


class QuoteCopiesOut(BaseModel):
    """The issues and decisions that still hold a copy of words a redaction hid.

    A redaction changes the transcript only: these items (their text and
    history) keep the words as they were copied, so whoever redacts may need
    to edit them. ``issues`` and ``decisions`` are the ones the reader may
    see; ``hidden_count`` counts the others of both kinds, which someone who
    can see them has to edit.
    """

    issues: list[QuoteCopyItemOut] = Field(default_factory=list)
    decisions: list[QuoteCopyItemOut] = Field(default_factory=list)
    hidden_count: int = 0


class PassageRedactOut(TranscriptChangeOut):
    """The result of a redaction: the passage now, and the issues that still hold a copy of its words."""

    quote_copies: QuoteCopiesOut = Field(default_factory=QuoteCopiesOut)
    #: Meeting proposals citing the passage (or its lineage) whose quote and text were cleared.
    proposals_cleared: int = 0
    #: What accepting those proposals made that may still hold the words (``summary``, ``action_item:<id>``);
    #: a summary still equal to the accepted text was replaced by the placeholder.
    proposal_results: list[str] = Field(default_factory=list)


class QuotePassageOut(BaseModel):
    """One passage of a quoted part: its words (the part's offsets applied), who said them and when."""

    number: int
    speaker: str | None
    start_ms: int | None
    text: str
    #: A chat message: when it was sent (a meeting's passage has ``start_ms``).
    said_at: datetime | None = None
    #: Known only from an export file somebody imported: the chat itself has not confirmed it.
    imported: bool = False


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
    is marked verified. ``span_dropped_at`` (null: never) is when a transcript
    edit, split or merge last changed the words an offset of the excerpt
    pointed at, so the quote now shows the whole passage at that end.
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
    span_dropped_at: datetime | None = None


class ConversationQuoteOut(BaseModel):
    """One quote of a meeting or a chat on a linked issue or page; only for a reader who may open the conversation.

    As ``MeetingQuoteOut``, for both kinds: ``ref`` is the conversation
    (``meeting:ACME/12``, ``chat:ACME/7``), ``at`` the meeting's start or when the
    chat's first quoted message was sent, ``anchor`` the first passage or
    message. A chat's quote has one part per message, each with ``said_at``
    and no ``start_ms``; ``verified`` is null for it, as only transcripts are
    verified. ``request`` is the state of the client request the issue is
    linked to in that chat (null: none).
    """

    kind: Literal["meeting", "chat"]
    ref: str
    title: str
    at: datetime
    link_id: int
    link_type: LinkType
    excerpt_id: int
    passage_number: int
    anchor: str
    speaker: str | None
    start_ms: int | None = None
    parts: list[QuotePartOut]
    text: str
    truncated: bool
    verified: bool | None = None
    provenance: LinkProvenanceOut
    span_dropped_at: datetime | None = None
    request: str | None = None
    #: Whether that is so of any message in it (``QuotePassageOut.imported``).
    imported: bool = False
