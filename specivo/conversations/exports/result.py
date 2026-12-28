"""What an export file holds, what was left out of it and why, and what is wrong with it."""

from __future__ import annotations

from array import array
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from specivo.core.constants import CHAT_EXPORT_MAX_BYTES

MAX_FILE_BYTES = CHAT_EXPORT_MAX_BYTES
MAX_MESSAGES = 500_000


class ErrorCode(StrEnum):
    """Why nothing of a file is taken."""

    TOO_LARGE = "too_large"
    BAD_ENCODING = "bad_encoding"
    BAD_JSON = "bad_json"
    TOO_DEEP = "too_deep"
    TOO_LONG = "too_long"
    TOO_MANY_MESSAGES = "too_many_messages"
    NOT_AN_EXPORT = "not_an_export"
    SEVERAL_CHATS = "several_chats"
    UNSUPPORTED_CHAT_TYPE = "unsupported_chat_type"
    BAD_FIELD = "bad_field"
    NO_UNIX_TIME = "no_unix_time"


ERROR_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.TOO_LARGE: "The file is larger than 50 MB",
    ErrorCode.BAD_ENCODING: "The file is not UTF-8 text",
    ErrorCode.BAD_JSON: "The file is not valid JSON, or it is cut off",
    ErrorCode.TOO_DEEP: "The file is nested too deeply",
    ErrorCode.TOO_LONG: "One entry of the file is too long",
    ErrorCode.TOO_MANY_MESSAGES: "The file has more than 500,000 messages",
    ErrorCode.NOT_AN_EXPORT: "The file is not the export of a chat",
    ErrorCode.SEVERAL_CHATS: "The file is an export of a whole account. Export one chat",
    ErrorCode.UNSUPPORTED_CHAT_TYPE: "Only supergroups and channels can be imported",
    ErrorCode.BAD_FIELD: "A field is missing or has an unexpected value",
    ErrorCode.NO_UNIX_TIME: "The times have no time zone. Export the chat with a current version of the app",
}


class SkipCode(StrEnum):
    """Why an entry of a file is no message to store."""

    SERVICE = "service"
    UNSUPPORTED = "unsupported"
    #: Nothing that can be stored: a poll, a place, a contact.
    NO_TEXT = "no_text"
    #: A message laid out in blocks (a table, buttons), whose words the file does not have as a text.
    RICH_TEXT = "rich_text"
    #: Without the account nobody can tell whether its owner is recorded.
    NO_SENDER = "no_sender"
    #: From the basic group a supergroup was made of; there it has another id.
    BEFORE_SUPERGROUP = "before_supergroup"


@dataclass(frozen=True, slots=True)
class ExportError:
    """What is wrong and where: ``messages[12].date_unixtime``. Never a value of the file."""

    code: ErrorCode
    path: str | None = None

    @property
    def message(self) -> str:
        return ERROR_MESSAGES[self.code]


class FatalExportError(Exception):
    """The file is not taken; carries an :class:`ExportError`."""

    def __init__(self, code: ErrorCode, path: str | None = None) -> None:
        super().__init__(code.value)
        self.error = ExportError(code, path)


@dataclass(frozen=True, slots=True)
class ExportAttachment:
    """What was attached, described; ``kind`` as in an ingest event."""

    kind: str
    filename: str | None = None
    content_type: str | None = None
    size: int | None = None
    duration_ms: int | None = None


@dataclass(frozen=True, slots=True)
class ExportMessage:
    """One message, with ids as a bot of the platform sees them."""

    #: Its place in the file, from 0; entries that are no messages count too.
    index: int
    external_id: str
    sent_at: datetime
    sender_id: str
    sender_name: str | None
    text: str
    reply_to: str | None = None
    topic_id: str | None = None
    edited_at: datetime | None = None
    attachments: tuple[ExportAttachment, ...] = ()


@dataclass(slots=True)
class ExportPerson:
    """An account that wrote in the chat, by its id; the name it has in the file last."""

    account_id: str
    name: str | None
    messages: int = 0


@dataclass(slots=True)
class ExportReport:
    """See the module docstring. With an ``error`` the rest says how far the file was read."""

    chat_id: str | None = None
    error: ExportError | None = None
    #: Everything in the list of messages, stored or not.
    entries: int = 0
    message_count: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None
    people: dict[str, ExportPerson] = field(default_factory=dict)
    skipped: Counter[SkipCode] = field(default_factory=Counter)
    #: The ids of the messages and their times (seconds), to compare with what is stored.
    ids: array[int] = field(default_factory=lambda: array("q"))
    times: array[int] = field(default_factory=lambda: array("q"))
    sample: list[ExportMessage] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ExportResult:
    report: ExportReport
    messages: Sequence[ExportMessage]
