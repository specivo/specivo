"""Request and response schemas of links from chat messages, and of issues made from requests."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from specivo.conversations.schemas.conversation import MessageRedactOut
from specivo.conversations.schemas.request import RequestOut
from specivo.schemas.passage_link import LinkType, QuoteCopiesOut, TargetType

_MAX_INT = 2_147_483_647


class ChatLinkCreate(BaseModel):
    """``POST .../chat/{n}/passages/{number}/links/``: link the message, or it and those after it, to an item."""

    model_config = ConfigDict(extra="forbid")

    target: str = Field(min_length=1, max_length=300, description="ACME-12 or wiki:ACME/slug")
    last: int | None = Field(
        default=None, gt=0, le=_MAX_INT, description="The last message of a range, by time, in the same thread"
    )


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
    """

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=1, max_length=1024)
    tracker_id: int = Field(gt=0, le=_MAX_INT)
    project_key: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=100_000)
    assigned_to_id: int | None = Field(default=None, gt=0, le=_MAX_INT)
    priority_id: int | None = Field(default=None, gt=0, le=_MAX_INT)
    copy_quote: bool | None = None

    @field_validator("subject")
    @classmethod
    def _strip_subject(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("subject must not be empty or whitespace only")
        return value.strip()


class RequestIssueOut(BaseModel):
    """The issue. ``quote_copied`` is false whatever was asked when words of the chat are hidden."""

    issue_id: int
    issue_ref: str
    url: str
    quote_copied: bool
    request: RequestOut


class ChatMessageRedactOut(MessageRedactOut):
    """The message after a redaction, and the issues that still hold a copy of it."""

    quote_copies: QuoteCopiesOut


class ChatMessageDeleteOut(BaseModel):
    """A message was deleted: the issues that still hold a copy of it."""

    quote_copies: QuoteCopiesOut
