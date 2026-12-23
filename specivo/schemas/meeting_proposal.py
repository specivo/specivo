"""Request and response schemas of meeting proposals (``/projects/{key}/meetings/{n}/proposals/``)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from specivo.services.meeting_proposal_payloads import BATCH_MAX, item_schemas_text

ProposalKind = Literal["summary", "decision", "action_item", "link"]
ProposalStatus = Literal["proposed", "accepted", "rejected"]


class ProposalBatchIn(BaseModel):
    """``POST /{n}/proposals/``: a batch of items, each checked on its own (a bad one is dropped, not the batch).

    An item is ``{kind, payload, passage_numbers, quote?}``; the payloads by kind:
    """

    model_config = ConfigDict(extra="forbid")

    items: list[dict[str, Any]] = Field(
        min_length=1,
        max_length=BATCH_MAX,
        description=(
            "Items {kind, payload, passage_numbers, quote?}. Payloads: " + item_schemas_text() + ". Every cited "
            "passage must exist; a quote must be a literal excerpt of the cited passages."
        ),
    )


class ProposalIssueIn(BaseModel):
    """For an action item: also create an issue of this tracker from it."""

    model_config = ConfigDict(extra="forbid")

    tracker_id: int = Field(gt=0)


class ProposalAcceptIn(BaseModel):
    """``POST /{n}/proposals/{id}/accept/``: optional edits laid over the payload, and an issue for an action item."""

    model_config = ConfigDict(extra="forbid")

    edits: dict[str, Any] | None = Field(
        default=None, description="Fields of the payload to change before accepting; null clears an optional one"
    )
    create_issue: ProposalIssueIn | None = None


class ProposalAgentOut(BaseModel):
    client: str | None = None
    key: str | None = None


class ProposalProvenanceOut(BaseModel):
    """Who proposed it and for whom, and who decided it, as the reader may see the people.

    ``acting``: ``on_behalf_of`` (``on_behalf_of`` names the person),
    ``autonomous``, or ``unknown`` (a row that recorded neither).
    ``confirmation``: ``unconfirmed`` while open; for an accepted one
    ``confirmed`` (a person in a browser), ``agent_confirmed`` (through an API
    key) or ``confirmed_channel_unknown`` (a login token); ``rejected``.
    People the reader may not list are ``a person``.
    """

    origin: str
    detail: str | None = None
    by: str | None = None
    agent: ProposalAgentOut | None = None
    acting: str
    on_behalf_of: str | None = None
    confirmation: str
    decided_by: str | None = None
    decided_on_behalf_of: str | None = None


class ProposalResultOut(BaseModel):
    """What accepting made (ids; read each through its own API)."""

    decision_id: int | None = None
    issue_id: int | None = None
    action_item_id: int | None = None
    passage_link_id: int | None = None


class ProposalOut(BaseModel):
    """A proposal of a meeting the reader may open. ``decided_payload``: what was accepted, when edited first."""

    id: int
    kind: ProposalKind
    status: ProposalStatus
    payload: dict[str, Any]
    decided_payload: dict[str, Any] | None = None
    passage_numbers: list[int]
    quote: str | None = None
    #: A cited passage was redacted: the quote is withheld and the text fields read as the placeholder.
    redacted: bool = False
    #: An import or a deleted passage made the cited numbers name other words: it can only be rejected.
    numbers_unknown: bool = False
    provenance: ProposalProvenanceOut
    result: ProposalResultOut | None = None
    created_at: datetime
    decided_at: datetime | None = None


class ProposalItemOutcomeOut(BaseModel):
    """One item of a batch: ``proposed`` (with ``id``) or ``dropped`` (with ``reason`` and ``message``)."""

    index: int
    status: Literal["proposed", "dropped"]
    kind: str | None = None
    id: int | None = None
    reason: str | None = None
    message: str | None = None


class ProposalBatchOut(BaseModel):
    proposed: int
    dropped: int
    items: list[ProposalItemOutcomeOut]
