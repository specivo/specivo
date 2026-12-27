"""The recording notice: its texts for administrators, what a bot gets to post, and what a chat shows of it."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from specivo.conversations.schemas.people import ParticipantUserOut
from specivo.conversations.transcripts.text import normalize

TEXT_MAX = 2000
DETAIL_MAX = 200

NoticeState = Literal["none", "posted", "pinned", "out_of_date"]
#: As stored: in lower case, with a hyphen (``th``, ``pt-br``).
NoticeLanguage = Annotated[
    str, Field(max_length=16, pattern=r"^[a-z]{2,3}(-[a-z0-9]{2,8})?$", description="For example th or pt-br")
]


def _line(value: str) -> str:
    line = normalize(value)
    if not line:
        raise ValueError("The value is empty")
    return line


Detail = Annotated[str, Field(min_length=1, max_length=DETAIL_MAX), AfterValidator(_line)]


class ChatNoticeOut(BaseModel):
    """What the people in a chat were told about the recording."""

    state: NoticeState = Field(description="out_of_date: a newer text exists that the bot has not posted yet")
    language: str | None = None
    version: int | None = None
    posted_at: datetime | None = None


class NoticeOut(BaseModel):
    """The notice a bot posts and pins; it reports ``language`` and ``version`` back."""

    language: str
    version: int
    text: str = Field(description="Plain text, ready to post")


class NoticeTextCreate(BaseModel):
    """``POST /admin/conversations/notice-texts/``: the next version of a language, active at once."""

    model_config = ConfigDict(extra="forbid")

    language: NoticeLanguage
    text: str = Field(max_length=TEXT_MAX, description="May hold [organisation] and [contact]")


class NoticeTextOut(BaseModel):
    language: str
    version: int
    text: str = Field(description="With its placeholders")
    filled_text: str | None = Field(
        description="As bots post it; null while the organisation or the contact is not set"
    )
    active: bool
    created_by: ParticipantUserOut | None = Field(description="Null for a default text")
    created_at: datetime


class NoticeSettings(BaseModel):
    """What fills the placeholders of every notice."""

    model_config = ConfigDict(extra="forbid")

    organisation: Detail = Field(description="Who records the chats")
    contact: Detail = Field(description="Where people ask questions, such as a mail address")


class NoticeSettingsOut(BaseModel):
    """Null until an administrator fills them in; a notice that needs one is not given out before."""

    organisation: str | None
    contact: str | None
