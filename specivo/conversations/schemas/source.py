"""Request and response schemas of sources and connect codes: what administrators and staff set up."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from specivo.conversations.schemas.conversation import ConversationAccess
from specivo.conversations.schemas.people import ParticipantUserOut

SOURCE_NAME_MAX = 100

#: Mail is a kind of the model that nothing feeds yet, so a source cannot be made for it.
SourceKind = Literal["telegram", "slack", "whatsapp", "teams", "generic"]
SourceStatus = Literal["active", "paused"]


def _one_line(value: str) -> str:
    line = " ".join(value.split())
    if not line or not line.isprintable():
        raise ValueError("The name must be one line of visible text")
    return line


SourceName = Annotated[str, Field(min_length=1, max_length=SOURCE_NAME_MAX), AfterValidator(_one_line)]
UserId = Annotated[int, Field(gt=0, le=2_147_483_647)]


class SourceSettings(BaseModel):
    """What the chats of a source follow."""

    model_config = ConfigDict(extra="forbid")

    require_notice: bool = Field(
        default=True, description="Whether a chat takes messages only after its bot posted the recording notice"
    )
    on_source_delete: Literal["purge", "hide"] = Field(
        default="purge", description="What happens here to a message deleted in the chat"
    )
    default_access: ConversationAccess = Field(
        default="members", description="Who may open a chat whose connect code does not say"
    )


class SourceSettingsUpdate(BaseModel):
    """Only the settings sent change."""

    model_config = ConfigDict(extra="forbid")

    require_notice: bool = True
    on_source_delete: Literal["purge", "hide"] = "purge"
    default_access: ConversationAccess = "members"


class SourceCreate(BaseModel):
    """``POST /conversation-sources/``."""

    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    name: SourceName
    service_account_id: UserId = Field(description="The only account that may send for this source")
    settings: SourceSettings = Field(default_factory=SourceSettings)


class SourceUpdate(BaseModel):
    """``PATCH /conversation-sources/{id}/``: only the fields sent change; 409 when ``lock_version`` is stale."""

    model_config = ConfigDict(extra="forbid")

    lock_version: int
    name: SourceName | None = None
    service_account_id: UserId | None = None
    settings: SourceSettingsUpdate | None = None
    status: SourceStatus | None = Field(
        default=None, description="paused: the source stores nothing new; deletions still count"
    )

    @model_validator(mode="after")
    def _stay_set(self) -> Self:
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be cleared")
        return self


class SourceOut(BaseModel):
    id: int
    kind: str
    name: str
    status: SourceStatus
    settings: SourceSettings
    service_account_id: int | None = Field(description="Null when the account was deleted: nobody can send then")
    service_account: ParticipantUserOut | None
    lock_version: int
    created_at: datetime
    updated_at: datetime


class ConnectCodeCreate(BaseModel):
    """``POST /projects/{key}/conversations/connect-codes/``."""

    model_config = ConfigDict(extra="forbid")

    access: ConversationAccess | None = Field(default=None, description="Left out: the source's default access")
    client_id: int | None = Field(
        default=None, gt=0, le=2_147_483_647, description="The client the chat is held with: one of the project's"
    )


class ConnectCodeOut(BaseModel):
    """A new code, shown this once."""

    id: int
    code: str = Field(description="Send it to the bot in the chat to connect. Works once")
    access: ConversationAccess | None
    expires_at: datetime
