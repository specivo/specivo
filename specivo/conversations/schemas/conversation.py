"""Request and response schemas of chats: the conversation, its members and its messages."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from specivo.conversations.schemas.history_import import HistoryImportOut
from specivo.conversations.schemas.notice import ChatNoticeOut
from specivo.conversations.schemas.people import ClientRefOut, ParticipantUserOut
from specivo.core.constants import CONVERSATION_RETENTION_MAX_DAYS

TITLE_MAX = 255
MAX_MEMBERS = 500

#: The kinds of the conversations routes; a meeting's conversation is reached through its meeting.
ConversationKind = Literal["chat", "email"]
ConversationAccess = Literal["project", "members"]
ConversationStatus = Literal["pending", "active", "paused", "archived"]
MemberRole = Literal["owner", "member"]


def _one_line(value: str) -> str:
    line = " ".join(value.split())
    if not line:
        raise ValueError("The title cannot be blank")
    return line


Title = Annotated[str, Field(min_length=1, max_length=TITLE_MAX), AfterValidator(_one_line)]


class MemberIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(gt=0, le=2_147_483_647)
    role: MemberRole = "member"


def _unique(members: list[MemberIn]) -> list[MemberIn]:
    if len({m.user_id for m in members}) != len(members):
        raise ValueError("Name each user once")
    return members


Members = Annotated[list[MemberIn], Field(max_length=MAX_MEMBERS), AfterValidator(_unique)]


class ConversationCreate(BaseModel):
    """``POST /projects/{key}/conversations/``: a new chat; its author is its first owner.

    By default only its members may open it. An agent acting for a person has
    to leave that person able to open it: name them, or give ``access: project``.
    """

    model_config = ConfigDict(extra="forbid")

    title: Title
    access: ConversationAccess = "members"
    members: Members = Field(default_factory=list, description="More members; the author need not be named")


class ConversationUpdate(BaseModel):
    """``PATCH .../chat/{n}/``: only the fields sent change; ``lock_version`` is required (409 when stale).

    ``status`` archived puts the chat away; active brings it back. The
    status of a pending chat cannot be changed here.
    """

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    title: Title | None = None
    access: ConversationAccess | None = None
    status: Literal["active", "paused", "archived"] | None = None
    client_id: int | None = Field(
        default=None, gt=0, le=2_147_483_647, description="One of the project's clients; null: none"
    )

    conversation_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=CONVERSATION_RETENTION_MAX_DAYS,
        description=(
            "Days the chat keeps its messages, not more than the instance keeps them (422); the project may ask for "
            "fewer, and the fewest count. Older ones are deleted for good once a day. A shorter time needs "
            "delete_conversations. null: no days of its own"
        ),
    )

    @model_validator(mode="after")
    def _required_stay_set(self) -> Self:
        for name in ("title", "access", "status"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class MembersReplace(BaseModel):
    """``PUT .../chat/{n}/members/``: the whole new list, with at least one owner.

    Members the caller sees as "Someone" (no id) cannot be named, so they stay.
    """

    model_config = ConfigDict(extra="forbid")

    members: Members
    lock_version: int = Field(description="The version the list was read at; 409 if the conversation changed since")


class MemberOut(BaseModel):
    user: ParticipantUserOut
    role: MemberRole
    origin: str = Field(description="person: added by hand; verified_identity: through a confirmed chat account")
    created_at: datetime


class ConversationListItem(BaseModel):
    ref: str = Field(description="chat:ACME/7")
    kind: ConversationKind
    number: int
    title: str | None
    access: ConversationAccess
    status: ConversationStatus
    client: ClientRefOut | None = Field(description="The client the chat is held with")
    notice: ChatNoticeOut
    author: ParticipantUserOut | None
    member_count: int
    last_message_at: datetime | None = Field(
        description="The latest message the source sent; one that only an imported export file has does not count"
    )
    lock_version: int
    created_at: datetime
    updated_at: datetime


class ConversationOut(ConversationListItem):
    conversation_retention_days: int | None = Field(description="Days this chat keeps its messages; null: no own days")
    legal_hold: bool | None = Field(description="Whether retention deletes nothing of it; null unless you may set it")
    history_import: HistoryImportOut | None = Field(
        description="The last import of older history from a file; null without one, or unless you may start one"
    )
    members: list[MemberOut]


class ThreadOut(BaseModel):
    id: int
    title: str | None


class AttachmentOut(BaseModel):
    """What was attached to a message. Specivo has no copy of the file."""

    kind: str = Field(description="voice, audio, video, photo, document, sticker or other")
    filename: str | None
    content_type: str | None
    size: int | None = Field(description="Bytes")
    duration_ms: int | None
    text: str | None = Field(description="Taken from the file, such as a voice transcript")


class ReactionOut(BaseModel):
    emoji: str
    count: int
    speaker_ids: list[int] = Field(description="The first 20 of them")


class MessageOut(BaseModel):
    """One message of a chat."""

    number: int
    occurred_at: datetime
    speaker: str | None = Field(description="The name in the chat")
    speaker_name: str | None = Field(description="Who that is, as the reader may see it, else the name in the chat")
    speaker_id: int | None
    thread: ThreadOut | None
    text: str
    text_origin: str
    imported: bool = Field(
        description="Whether only an export file somebody imported says so; the chat itself has not confirmed it"
    )
    imported_by: ParticipantUserOut | None = Field(
        description="Who imported that file, as the reader may see them; null when not known any more"
    )
    truncated: bool = Field(description="Whether a text was longer than 10,000 characters and cut")
    is_reply: bool = Field(description="Whether it answers another message")
    reply_to_number: int | None = Field(description="That message; null while it has not been recorded")
    attachments: list[AttachmentOut]
    reactions: list[ReactionOut]
    edited: bool = Field(description="Whether it was edited in the chat")
    deleted: bool = Field(description="Whether it was deleted; its text then reads [deleted]")
    state: str
    lock_version: int
    created_at: datetime
    updated_at: datetime


class MessageRedactOut(BaseModel):
    """The message after a redaction; null when only the history of a removed one was hidden."""

    message: MessageOut | None
    redaction_id: uuid.UUID | None = Field(description="Null when there was nothing left to hide")
