"""Request and response schemas of requests: client messages of a chat that wait for staff."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from specivo.conversations.models.request import MESSAGE_REMOVED, REASON_MAX
from specivo.conversations.schemas.people import ClientRefOut, ParticipantUserOut

RequestStatus = Literal["open", "answered", "linked", "dismissed"]
SuggestionKind = Literal["request", "no_reply_needed"]
SuggestionStatus = Literal["proposed", "accepted", "rejected"]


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


class RequestMark(BaseModel):
    """``POST .../chat/{n}/passages/{number}/request/``: the message becomes a request."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int | None = Field(
        default=None,
        description="The lock_version of the message as you read it: 409 when it was edited or hidden since",
    )


class RequestDismiss(BaseModel):
    """``POST .../conversation-requests/{id}/dismiss/``: it needs no answer and no issue."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    reason: Reason | None = Field(default=None, description="Shown to everybody who may open the chat")


class RequestReopen(BaseModel):
    """``POST .../conversation-requests/{id}/reopen/``: it waits again."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int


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

    @property
    def project_key(self) -> str:
        return self.ref.partition(":")[2].rpartition("/")[0]


class RequestOut(BaseModel):
    """A request. It holds no words of the chat: the messages are read there, by their numbers."""

    id: int
    conversation: RequestConversationOut
    thread_id: int | None = Field(description="Null: outside every thread")
    first_number: int
    last_number: int
    requester: str | None = Field(description="Who asked, as the chat names them")
    imported: bool = Field(
        description="Whether its first message, and so who asked, is known only from an export file somebody imported"
    )
    status: RequestStatus
    opened_at: datetime = Field(description="When its first message was sent")
    waiting_since: datetime = Field(description="From when the gap counts; later than opened_at once reopened")
    due_at: datetime = Field(description="Open: the answer is due. Answered: the issue is, where the project wants one")
    waited_hours: float | None = Field(
        description="Working hours of the project since waiting_since; null once it needs nothing any more"
    )
    overdue: bool
    answered_number: int | None = Field(description="The answer; null when a reaction was one")
    answered_at: datetime | None
    issue: RequestIssueRef | None = Field(description="Null also when the caller may not see it")
    assignee: ParticipantUserOut | None
    dismissed_by: ParticipantUserOut | None
    dismiss_reason: str | None = Field(description="message_removed: its messages were deleted")
    origin: str = Field(
        description="rule: opened by a client's message; person, agent: marked by hand; llm, and agent with a "
        "confirmed_by: from a suggestion somebody accepted"
    )
    created_by: ParticipantUserOut | None
    on_behalf_of: ParticipantUserOut | None
    confirmed_by: ParticipantUserOut | None = Field(description="Who accepted the suggestion it was made from")
    lock_version: int
    created_at: datetime
    updated_at: datetime


class SuggestionOut(BaseModel):
    """A suggestion about messages of a chat. It holds no words of the chat: the messages are read there."""

    id: int
    kind: SuggestionKind = Field(description="request: they look like one; no_reply_needed: the request needs none")
    passage_numbers: list[int] = Field(description="The messages it is about")
    request_id: int | None = Field(description="no_reply_needed: the request; an accepted request: what it became")
    status: SuggestionStatus
    origin: Literal["agent", "llm"]
    model: str | None = Field(description="llm: the project's model")
    proposed_by: ParticipantUserOut | None = Field(description="The agent, or who started the run of the model")
    on_behalf_of: ParticipantUserOut | None
    autonomous: bool = Field(description="Nobody asked for it")
    decided_by: ParticipantUserOut | None
    decided_on_behalf_of: ParticipantUserOut | None
    decided_channel: Literal["browser", "api_key", "login_token"] | None = Field(
        description="browser: a person signed in; api_key: an agent; login_token: a script with a person's sign-in"
    )
    decided_at: datetime | None
    created_at: datetime


class SuggestionsOut(BaseModel):
    available: bool = Field(description="Whether the project has an AI provider that can be asked for suggestions")
    items: list[SuggestionOut]


class RequestNumbers(BaseModel):
    """How some requests are handled. ``open`` and ``overdue`` are as of now, the rest of those begun in the period."""

    open: int = Field(description="Waiting for an answer now, however old")
    overdue: int = Field(description="Past their time now: no answer, or no issue where the project wants one")
    answered: int
    linked: int
    dismissed: int
    oldest_open_hours: float | None = Field(description="Working hours the oldest open one has waited")
    median_answer_hours: float | None = Field(
        description="Working hours to the first answer, from the reopening on if there was one"
    )


class ClientRequests(RequestNumbers):
    client: ClientRefOut | None = Field(description="Null: chats without a client of this project")


class AssigneeRequests(RequestNumbers):
    assignee: ParticipantUserOut | None = Field(description="Null: requests nobody is assigned to")


class RequestReport(BaseModel):
    total: RequestNumbers
    clients: list[ClientRequests]
    assignees: list[AssigneeRequests]
