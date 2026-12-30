"""What a bot service sends and gets: the facts of a chat, its cursors, and batches of events.

Everything here comes from outside. Ids are kept as sent (visible characters
only, at most :data:`EXTERNAL_ID_MAX`); names and texts are cleaned where
they are stored. A field nobody knows is refused, so a bot that sends
something this version does not store learns it instead of losing it.
"""

from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)

from specivo.conversations.schemas.notice import ChatNoticeOut, NoticeLanguage

EXTERNAL_ID_MAX = 200
CURSOR_MAX = 500
#: Events in one call.
MAX_EVENTS = 500
#: Attachments of one message.
MAX_ATTACHMENTS = 20
#: Bytes of one call's body.
MAX_BODY_BYTES = 1024 * 1024
_BIGINT_MAX = 9_223_372_036_854_775_807

IngestMode = Literal["live", "backfill"]
EventResult = Literal["stored", "updated", "duplicate", "stale", "dropped", "invalid", "paused"]


def _visible(value: str) -> str:
    if not value.isprintable():
        raise ValueError("Only visible characters are allowed")
    return value


def _symbol(value: str) -> str:
    """An emoji, or a platform's name of one. Joiners and tags are part of some emoji; bidi marks are not."""
    for ch in value:
        kind = unicodedata.category(ch)
        invisible = kind == "Cf" and ch != "\u200d" and not "\U000e0020" <= ch <= "\U000e007f"
        if ch.isspace() or invisible or kind in ("Cc", "Cs"):
            raise ValueError("Spaces, control characters and invisible marks are not allowed")
    if all(unicodedata.category(ch) in ("Cf", "Mn", "Me") for ch in value):
        raise ValueError("The emoji is empty")
    return value


def _written_time(value: Any) -> Any:
    # Digits alone would be read as seconds since 1970, without an offset.
    if not isinstance(value, str | datetime) or (isinstance(value, str) and "-" not in value.strip()[1:]):
        raise ValueError("A time is written as text, for example 2026-12-03T10:41:00+07:00")
    return value


ExternalId = Annotated[StrictStr, Field(min_length=1, max_length=EXTERNAL_ID_MAX), AfterValidator(_visible)]
CursorValue = Annotated[StrictStr, Field(max_length=CURSOR_MAX), AfterValidator(_visible)]
BigNumber = Annotated[StrictInt, Field(ge=0, le=_BIGINT_MAX)]
SentAt = Annotated[AwareDatetime, BeforeValidator(_written_time)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatUpsert(_In):
    """``PUT .../chats/{external_chat_id}/``: what the platform says about the chat; only the fields sent change."""

    title: StrictStr | None = Field(default=None, max_length=1000)
    type: ExternalId | None = Field(default=None, max_length=32, description="group, channel, ... as the source says")
    can_read_all: StrictBool | None = Field(default=None, description="Whether the bot sees every message")
    member_count: StrictInt | None = Field(default=None, ge=0, le=100_000_000)
    connect_code: StrictStr | None = Field(default=None, max_length=64, description="Needed the first time only")


class Cursor(_In):
    """The bot's own reading positions, kept for it."""

    stream: CursorValue | None = None
    backfill: CursorValue | None = None


class CursorPut(_In):
    """``PUT .../cursor/``: stored only while the current cursor is ``expected``, the one last read."""

    expected: Cursor
    cursor: Cursor


class CursorOut(BaseModel):
    cursor: Cursor


class Sender(_In):
    external_user_id: ExternalId
    display_name: StrictStr | None = Field(default=None, max_length=1000)
    username: StrictStr | None = Field(default=None, max_length=1000)
    is_bot: StrictBool = False


class ThreadIn(_In):
    """The topic or thread a message belongs to, by its id alone.

    A ``title`` is dropped here, whatever it is: many platforms make it of a
    message's words, and nothing says of which message, so it could not go
    when that message is deleted or hidden.
    """

    external_id: ExternalId

    @model_validator(mode="before")
    @classmethod
    def _without_title(cls, value: Any) -> Any:
        return {k: v for k, v in value.items() if k != "title"} if isinstance(value, dict) else value


class AttachmentIn(_In):
    """What was attached, described; the file itself is not taken."""

    kind: Literal["voice", "audio", "video", "photo", "document", "sticker", "other"]
    filename: StrictStr | None = Field(default=None, max_length=1000)
    content_type: Annotated[StrictStr, Field(max_length=255), AfterValidator(_visible)] | None = None
    size: BigNumber | None = Field(default=None, description="Bytes")
    duration_ms: BigNumber | None = None
    external_file_id: Annotated[StrictStr, Field(max_length=500), AfterValidator(_visible)] | None = None
    text: StrictStr | None = Field(default=None, description="Taken from the file, such as a voice transcript")


class MessageEvent(_In):
    """The state of one message: an edit is the same event, complete, with a higher ``version``."""

    type: Literal["message"]
    external_id: ExternalId = Field(description="The message's id at the source, unique in the chat")
    version: StrictInt = Field(default=0, ge=0, le=_BIGINT_MAX, description="0 for the first form, then growing")
    occurred_at: SentAt = Field(description="When it was sent, with an offset")
    sender: Sender | None = Field(default=None, description="Left out only for what nobody sent (a system message)")
    text: StrictStr = Field(description="Empty only for a message with attachments")
    text_origin: Literal["typed", "transcription", "caption", "system"] = "typed"
    reply_to_external_id: ExternalId | None = None
    thread: ThreadIn | None = None
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


class DeleteEvent(_In):
    """The message was deleted in the chat, or its sender asked the bot to forget it."""

    type: Literal["delete"]
    external_id: ExternalId = Field(description="The deleted message's id")


class ReactionEvent(_In):
    """Somebody put an emoji on a message or took it back."""

    type: Literal["reaction"]
    external_id: ExternalId = Field(description="The message's id")
    occurred_at: SentAt = Field(description="When; of two events about one reaction the later one counts")
    sender: Sender
    emoji: Annotated[StrictStr, Field(min_length=1, max_length=64), AfterValidator(_symbol)]
    action: Literal["add", "remove"]


class MemberEvent(_In):
    """Somebody joined the chat or left it."""

    type: Literal["member"]
    occurred_at: SentAt
    sender: Sender = Field(description="Who joined or left")
    action: Literal["joined", "left"]


class NoticeEvent(_In):
    """The bot posted the recording notice, or pinned or unpinned it: the same event again with the new ``pinned``."""

    type: Literal["notice"]
    external_id: ExternalId = Field(description="The id of the message that holds the notice")
    occurred_at: SentAt = Field(description="When it was posted")
    language: NoticeLanguage = Field(description="As the notice was given out")
    version: StrictInt = Field(ge=1, le=2_147_483_647, description="As the notice was given out")
    pinned: StrictBool = Field(description="Whether the message is pinned in the chat now")


Event = Annotated[MessageEvent | DeleteEvent | ReactionEvent | MemberEvent | NoticeEvent, Field(discriminator="type")]


class EventsIn(BaseModel):
    """The body of ``POST .../events/`` as documented; each event is checked on its own."""

    mode: IngestMode = Field(default="live", description="backfill: older history, which opens no requests")
    events: list[Event] = Field(max_length=MAX_EVENTS)


class FieldProblem(BaseModel):
    field: str
    message: str


class EventOut(BaseModel):
    """What became of one event, in the order sent."""

    index: int
    external_id: str | None
    result: EventResult
    number: int | None = Field(default=None, description="The message's number in the conversation")
    reason: str | None = Field(default=None, description="Why it was dropped, or what kept it out for now")
    truncated: bool = Field(default=False, description="Whether a text was longer than 10,000 characters and cut")
    errors: list[FieldProblem] = Field(default_factory=list)


class EventsOut(BaseModel):
    ref: str
    results: list[EventOut]


class SourceChatOut(BaseModel):
    """A connected chat as its bot sees it: the platform's facts, never what Specivo's readers changed or stored."""

    external_chat_id: str
    ref: str
    status: str
    title: str | None
    type: str | None
    can_read_all: bool | None
    member_count: int | None
    history_starts_at: datetime | None
    notice: ChatNoticeOut = Field(description="out_of_date: post and pin the current notice again")


class ChatSettingsOut(BaseModel):
    require_notice: bool
    on_source_delete: str


class ConnectedChatOut(SourceChatOut):
    settings: ChatSettingsOut
