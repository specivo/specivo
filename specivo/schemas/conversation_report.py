"""The two reports about conversations with clients."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from specivo.conversations.schemas.people import ClientRefOut
from specivo.conversations.schemas.request import RequestReport


class ConversationRequestReport(RequestReport):
    """``from`` and ``to`` are days in ``timezone``, that of the project's working hours; both belong to the period."""

    from_: date = Field(serialization_alias="from")
    to: date
    timezone: str


class ClientActivity(BaseModel):
    """Changes of a client's issues against what was said in its chats, both as the reader may see them."""

    client: ClientRefOut
    new_issues: int
    status_changes: int
    comments: int
    client_messages: int
    staff_messages: int
    last_message_at: datetime | None = Field(
        description="The latest message in the chats the reader may open, also a bot's or an older one"
    )
    silent: bool = Field(description="Its issues changed and nobody wrote in the chats the reader may open")
    no_visible_chat: bool = Field(description="It has no chat the reader may open; whether it has another is not told")


class ClientActivityReport(BaseModel):
    days: int
    since: datetime
    until: datetime
    items: list[ClientActivity]
