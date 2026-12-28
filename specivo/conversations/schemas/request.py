"""Request and response schemas of requests: client messages of a chat that wait for staff."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from specivo.conversations.models.request import MESSAGE_REMOVED, REASON_MAX
from specivo.conversations.schemas.people import ClientRefOut, ParticipantUserOut

RequestStatus = Literal["open", "answered", "linked", "dismissed"]


def _reason(value: str) -> str | None:
    line = " ".join(value.split())
    if line == MESSAGE_REMOVED:
        raise ValueError("This reason is set when the messages were deleted")
    return line or None


Reason = Annotated[str, Field(max_length=REASON_MAX), AfterValidator(_reason)]


class RequestUpdate(BaseModel):
    """``PATCH .../conversation-requests/{id}/``: who takes care of it; null: nobody."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    assignee_id: int | None = Field(gt=0, le=2_147_483_647)


class RequestDismiss(BaseModel):
    """``POST .../conversation-requests/{id}/dismiss/``: it needs no answer and no issue."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    reason: Reason | None = Field(default=None, description="Shown to everybody who may open the chat")


class RequestIssueRef(BaseModel):
    ref: str
    title: str
    url: str


class RequestConversationOut(BaseModel):
    """The chat a request is in."""

    ref: str = Field(description="chat:ACME/7")
    number: int
    title: str | None
    client: ClientRefOut | None


class RequestOut(BaseModel):
    """A request. It holds no words of the chat: the messages are read there, by their numbers."""

    id: int
    conversation: RequestConversationOut
    thread_id: int | None = Field(description="Null: outside every thread")
    first_number: int
    last_number: int
    requester: str | None = Field(description="Who asked, as the chat names them")
    status: RequestStatus
    opened_at: datetime = Field(description="When its first message was sent")
    waiting_since: datetime = Field(description="From when the gap counts; later than opened_at once reopened")
    due_at: datetime = Field(description="Open: the answer is due. Answered: the issue is, where the project wants one")
    overdue: bool
    answered_number: int | None = Field(description="The answer; null when a reaction was one")
    answered_at: datetime | None
    issue: RequestIssueRef | None = Field(description="Null also when the caller may not see it")
    assignee: ParticipantUserOut | None
    dismissed_by: ParticipantUserOut | None
    dismiss_reason: str | None = Field(description="message_removed: its messages were deleted")
    origin: str = Field(description="rule: opened by a client's message; person, agent: marked by hand")
    created_by: ParticipantUserOut | None
    on_behalf_of: ParticipantUserOut | None
    lock_version: int
    created_at: datetime
    updated_at: datetime
