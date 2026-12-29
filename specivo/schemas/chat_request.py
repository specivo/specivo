"""Request and response schemas of links from chat messages, and of issues made from requests."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from specivo.conversations.api import EXCERPT_MAX_PARTS
from specivo.conversations.schemas.conversation import MessageRedactOut
from specivo.conversations.schemas.request import RequestOut, SuggestionOut
from specivo.schemas.passage_link import LinkType, QuoteCopiesOut, TargetType

_MAX_INT = 2_147_483_647


class ChatLinkCreate(BaseModel):
    """``POST .../chat/{n}/passages/{number}/links/``: link the message, or it and those after it, to an item."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=300, description="ACME-12 or wiki:ACME/slug")
    last: int | None = Field(
        default=None, gt=0, le=_MAX_INT, description="The last message of a range, by time, in the same thread"
    )


class RequestLinkCreate(BaseModel):
    """``POST .../conversation-requests/{id}/link/``: link the request's first message to an issue."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=300, description="ACME-12")
    lock_version: int


class ChatLinkOut(BaseModel):
    """A link whose target the reader may see; links to anything else are left out."""

    id: int
    numbers: list[int] = Field(description="The messages, by time")
    link_type: LinkType
    target_type: TargetType
    target_ref: str
    target_title: str
    url: str
    origin: str
    created_at: datetime


class RequestIssueCreate(BaseModel):
    """``POST .../conversation-requests/{id}/issue/``: an issue made from a request.

    ``project_key`` defaults to the chat's project. ``copy_quote`` copies the
    client's messages into the description, where every reader of the issue
    sees them; it defaults to true only for a chat open to its project and an
    issue in that same project when that is not public.

    Only messages the caller has read are copied: ``numbers`` names them, and
    the issue is linked to them. A request of one message needs no ``numbers``;
    copying from one of several does (422). A client may also edit a message
    meanwhile: with ``versions`` the issue is made only while every message
    still reads as it did.
    """

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=1024)
    tracker_id: int = Field(gt=0, le=_MAX_INT)
    project_key: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=100_000)
    assigned_to_id: int | None = Field(default=None, gt=0, le=_MAX_INT)
    priority_id: int | None = Field(default=None, gt=0, le=_MAX_INT)
    copy_quote: bool | None = None
    numbers: list[Annotated[int, Field(gt=0, le=_MAX_INT)]] | None = Field(
        default=None,
        min_length=1,
        max_length=EXCERPT_MAX_PARTS,
        description="The messages of the request the issue is made from; the first ones of it when left out",
    )
    versions: list[int] | None = Field(
        default=None,
        description=(
            "The lock_version of each message in numbers, in the same order, as you read it: 409 when one was edited, "
            "hidden or deleted since. Without it the messages are copied as they read when the issue is made, even "
            "when that is not what you read"
        ),
    )
    lock_version: int | None = Field(
        default=None,
        description="409 when the request has changed since, as when it got another message (an edit does not count)",
    )

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("subject must not be empty or whitespace only")
        return value.strip()

    @model_validator(mode="after")
    def _one_version_each(self) -> Self:
        if self.versions is not None and len(self.versions) != len(self.numbers or ()):
            raise ValueError("versions needs one entry for each entry of numbers")
        return self


class RequestIssueOut(BaseModel):
    """The issue. ``quote_copied`` is false whatever was asked when words of the chat are hidden."""

    issue_id: int
    issue_ref: str
    url: str
    quote_copied: bool
    request: RequestOut


class SuggestedIssue(BaseModel):
    ref: str
    title: str
    url: str
    score: float = Field(description="Cosine similarity: 1 is the same meaning")


class SuggestedIssuesOut(BaseModel):
    """The nearest issues of the project the caller may see, best first."""

    available: bool = Field(description="False without an embedding model")
    indexed: bool = Field(description="Whether the request's messages have a vector yet; they get one in a while")
    imported: bool = Field(
        default=False,
        description="Whether the text that was compared has words known only from an export file somebody imported",
    )
    items: list[SuggestedIssue]


class SuggestionsIn(BaseModel):
    """``POST .../chat/{n}/request-suggestions/``: what an agent suggests, each item checked on its own."""

    model_config = ConfigDict(extra="forbid")

    items: list[Any] = Field(
        min_length=1,
        max_length=50,
        description=(
            "Items {kind, passage_numbers, quote}. kind: request (clients' messages in no request that look like "
            "one) or no_reply_needed (all the messages of one open request that needs no reply). At most 20 "
            "numbers, of one thread; those of a request follow each other. quote: a literal excerpt of one of "
            "these messages; it is checked, not stored."
        ),
    )


class SuggestionOutcomeOut(BaseModel):
    index: int
    status: Literal["proposed", "dropped"]
    reason: str | None = Field(
        default=None,
        description=(
            "Why it was dropped: invalid, message_not_found, not_a_client_message, several_threads, "
            "messages_in_between, "
            "quote_not_in_messages, already_a_request, no_open_request, request_has_more_messages, "
            "already_suggested or too_many_open_suggestions"
        ),
    )
    suggestion: SuggestionOut | None = None


class SuggestionOutcomesOut(BaseModel):
    items: list[SuggestionOutcomeOut]


class SuggestionAcceptedOut(BaseModel):
    suggestion: SuggestionOut
    request: RequestOut


class SuggestionRunOut(BaseModel):
    queued: bool = Field(description="False when no worker could be reached; try again later")


class ChatMessageRedactOut(MessageRedactOut):
    """The message after a redaction, and the issues that still hold a copy of it."""

    quote_copies: QuoteCopiesOut


class ChatMessageDeleteOut(BaseModel):
    """A message was deleted: the issues that still hold a copy of it."""

    quote_copies: QuoteCopiesOut
