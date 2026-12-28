"""``result.json`` of Telegram Desktop: the machine-readable export of one chat.

The file is one object: ``name``, ``type``, ``id`` and ``messages``. An
export of a whole account has ``chats`` or ``about`` instead and is refused.

Ids
    A bot sees a supergroup or channel ``5`` as ``-1000000000005`` and its
    messages under the ids the file has, so what the bot recorded and what the
    file holds meet. In a basic group and in a private chat every account
    counts its own message ids: a file of one cannot be matched and is
    refused (``unsupported_chat_type``). For the same reason messages from the
    time before a group became a supergroup (ids below zero) are left out.
Times
    ``date`` is the local time of whoever exported, without a zone. Only
    ``date_unixtime`` counts.
Text
    A string, or a list of strings and formatted pieces: the words of the
    pieces are kept, their formatting and the address behind a link are not.
Topics
    No message names its topic. A topic starts with the service message
    ``topic_created``; what answers it belongs to it, and so do the answers
    to those. An answer to the topic's first entry is only a post in it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, TypeGuard

from specivo.conversations.exports.json_stream import Reader
from specivo.conversations.exports.result import (
    MAX_FILE_BYTES,
    MAX_MESSAGES,
    ErrorCode,
    ExportAttachment,
    ExportMessage,
    ExportPerson,
    ExportReport,
    FatalExportError,
    SkipCode,
)

#: Where a bot's ids of supergroups and channels begin.
_CHANNEL_BASE = 1_000_000_000_000
_SUPPORTED = frozenset({"private_supergroup", "public_supergroup", "private_channel", "public_channel"})
_OTHER_TYPES = frozenset(
    {"personal_chat", "bot_chat", "saved_messages", "replies", "verification_codes", "private_group"}
)
_ACCOUNT_KEYS = frozenset({"chats", "about", "personal_information"})
_MAX_ID = 2**53
#: The year 2286; a later time is not one.
_MAX_TIME = 10**10
_MAX_SIZE = 2**53
_MAX_SECONDS = 10**9
#: Characters kept of a name while a file is counted: there can be a person for every message.
_NAME_SHOWN = 255
_FROM_ID = re.compile(r"(user|chat|channel)([1-9][0-9]{0,15})", re.ASCII)
_SURROGATE = re.compile("[\ud800-\udfff]")
_KINDS = {
    "sticker": "sticker",
    "video_message": "video",
    "animation": "video",
    "video_file": "video",
    "voice_message": "voice",
    "audio_file": "audio",
}


def scan(content: bytes, *, sample: int) -> ExportReport:
    report = ExportReport()
    try:
        for entry in _entries(content, report):
            if isinstance(entry, ExportMessage):
                _count(report, entry, sample)
            elif entry is not None:
                report.skipped[entry] += 1
    except FatalExportError as exc:
        report.error = exc.error
    return report


def messages(content: bytes) -> Iterator[ExportMessage]:
    return (entry for entry in _entries(content, ExportReport()) if isinstance(entry, ExportMessage))


def _count(report: ExportReport, message: ExportMessage, sample: int) -> None:
    report.message_count += 1
    report.ids.append(int(message.external_id))
    report.times.append(int(message.sent_at.timestamp()))
    report.first_at = min(report.first_at or message.sent_at, message.sent_at)
    report.last_at = max(report.last_at or message.sent_at, message.sent_at)
    name = message.sender_name[:_NAME_SHOWN] if message.sender_name else None
    person = report.people.setdefault(message.sender_id, ExportPerson(message.sender_id, name))
    person.name = name or person.name
    person.messages += 1
    if len(report.sample) < sample:
        report.sample.append(message)


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------


def _entries(content: bytes, report: ExportReport) -> Iterator[ExportMessage | SkipCode]:
    """The messages of the file and why others are none; notes the chat and the entries in *report*."""
    if len(content) > MAX_FILE_BYTES:
        raise FatalExportError(ErrorCode.TOO_LARGE)
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise FatalExportError(ErrorCode.BAD_ENCODING)
    reader = Reader(content)
    head: dict[str, Any] = {}
    listed = False
    for key in reader.members():
        if key in _ACCOUNT_KEYS:
            raise FatalExportError(ErrorCode.SEVERAL_CHATS)
        if key == "messages":
            if listed or not reader.is_array():
                raise FatalExportError(ErrorCode.NOT_AN_EXPORT, key)
            listed = True
            yield from _listed(reader, report)
        elif key in ("type", "id"):
            head[key] = reader.value()
        else:
            reader.skip()
    reader.end()
    if not listed:
        raise FatalExportError(ErrorCode.NOT_AN_EXPORT)
    report.chat_id = _chat_id(head)


def _chat_id(head: dict[str, Any]) -> str:
    kind, number = head.get("type"), head.get("id")
    if kind not in _SUPPORTED:
        known = isinstance(kind, str) and kind in _OTHER_TYPES
        raise FatalExportError(ErrorCode.UNSUPPORTED_CHAT_TYPE if known else ErrorCode.NOT_AN_EXPORT, "type")
    if not _is_id(number) or number < 1:
        raise FatalExportError(ErrorCode.NOT_AN_EXPORT, "id")
    return str(-(_CHANNEL_BASE + number))


def _listed(reader: Reader, report: ExportReport) -> Iterator[ExportMessage | SkipCode]:
    topics: dict[int, int] = {}
    for index in reader.items():
        if index >= MAX_MESSAGES:
            raise FatalExportError(ErrorCode.TOO_MANY_MESSAGES)
        report.entries = index + 1
        try:
            entry = reader.value()
        except FatalExportError as exc:
            raise FatalExportError(exc.error.code, f"messages[{index}]") from None
        yield _Entry(entry, index).read(topics)


# ---------------------------------------------------------------------------
# One entry
# ---------------------------------------------------------------------------


class _Entry:
    """One element of ``messages``."""

    def __init__(self, raw: Any, index: int) -> None:
        self.index = index
        if not isinstance(raw, dict):
            raise self._bad(None)
        self.raw = raw

    def read(self, topics: dict[int, int]) -> ExportMessage | SkipCode:
        number = self.raw.get("id")
        if not _is_id(number):
            raise self._bad("id")
        kind = self.raw.get("type")
        if kind == "service":
            if self.raw.get("action") == "topic_created":
                topics[number] = number
            return SkipCode.SERVICE
        if kind != "message":
            return SkipCode.UNSUPPORTED
        reply_to, topic = self._place(number, topics)
        if number < 1:
            return SkipCode.BEFORE_SUPERGROUP
        if self.raw.get("rich_message") is not None:
            return SkipCode.RICH_TEXT
        sent_at, edited = self._time("date_unixtime"), self.raw.get("edited_unixtime")
        sender = self._sender()
        if sender is None:
            return SkipCode.NO_SENDER
        text, attachments = self._text(), self._attachments()
        if not text.strip() and not attachments:
            return SkipCode.NO_TEXT
        return ExportMessage(
            index=self.index,
            external_id=str(number),
            sent_at=sent_at,
            sender_id=sender,
            sender_name=self._string("from"),
            text=text,
            reply_to=reply_to,
            topic_id=topic,
            edited_at=None if edited is None else self._time("edited_unixtime"),
            attachments=attachments,
        )

    def _bad(self, name: str | None, code: ErrorCode = ErrorCode.BAD_FIELD) -> FatalExportError:
        return FatalExportError(code, f"messages[{self.index}]" + (f".{name}" if name else ""))

    def _place(self, number: int, topics: dict[int, int]) -> tuple[str | None, str | None]:
        """The answered message and the topic; an answer to a message of another chat is none."""
        answered = self.raw.get("reply_to_message_id")
        if answered is None or self.raw.get("reply_to_peer_id") is not None:
            return None, None
        if not _is_id(answered):
            raise self._bad("reply_to_message_id")
        topic = topics.get(answered)
        if topic is not None:
            topics[number] = topic
        reply_to = str(answered) if answered > 0 and answered != topic else None
        return reply_to, str(topic) if topic is not None and topic > 0 else None

    def _time(self, name: str) -> datetime:
        value = self.raw.get(name)
        if value is None:
            raise self._bad(name, ErrorCode.NO_UNIX_TIME)
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 11:
            raise self._bad(name)
        seconds = int(value)
        if not 0 < seconds < _MAX_TIME:
            raise self._bad(name)
        return datetime.fromtimestamp(seconds, UTC)

    def _sender(self) -> str | None:
        """The account as a bot sees it: people by their id, groups and channels below zero."""
        value = self.raw.get("from_id")
        if value is None:
            return None
        found = _FROM_ID.fullmatch(value) if isinstance(value, str) else None
        if found is None:
            raise self._bad("from_id")
        kind, number = found.group(1), int(found.group(2))
        return str({"user": number, "chat": -number, "channel": -(_CHANNEL_BASE + number)}[kind])

    def _string(self, name: str) -> str | None:
        value = self.raw.get(name)
        if value is None:
            return None
        if not isinstance(value, str):
            raise self._bad(name)
        return _storable(value)

    def _text(self) -> str:
        value = self.raw.get("text")
        if value is None:
            return ""
        if isinstance(value, str):
            return _storable(value)
        if not isinstance(value, list):
            raise self._bad("text")
        words: list[str] = []
        for at, piece in enumerate(value):
            word = piece.get("text") if isinstance(piece, dict) else piece
            if not isinstance(word, str):
                raise self._bad(f"text[{at}]")
            words.append(word)
        return _storable("".join(words))

    def _attachments(self) -> tuple[ExportAttachment, ...]:
        raw = self.raw
        if raw.get("photo") is not None:
            return (ExportAttachment("photo", size=_amount(raw.get("photo_file_size"), _MAX_SIZE)),)
        if raw.get("file") is None:
            return ()
        media, seconds = raw.get("media_type"), _amount(raw.get("duration_seconds"), _MAX_SECONDS)
        content_type = self._string("mime_type") or ""
        attachment = ExportAttachment(
            kind=_KINDS.get(media, "document") if isinstance(media, str) else "document",
            filename=self._string("file_name") or _name_of(self._string("file")),
            content_type=content_type if 0 < len(content_type) < 256 and content_type.isprintable() else None,
            size=_amount(raw.get("file_size"), _MAX_SIZE),
            duration_ms=None if seconds is None else seconds * 1000,
        )
        return (attachment,)


def _name_of(file: str | None) -> str | None:
    """The name in the path of an exported file; a file left out has a remark in brackets there."""
    return None if not file or file.startswith("(") else PurePosixPath(file).name[:1000] or None


def _is_id(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and -_MAX_ID < value < _MAX_ID


def _amount(value: Any, limit: int) -> int | None:
    """A size or a length, None when the file has none that can be."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= limit else None


def _storable(value: str) -> str:
    """Half a character pair, which JSON can escape and UTF-8 cannot hold, becomes the replacement character."""
    return _SURROGATE.sub("\ufffd", value) if not value.isascii() else value


__all__ = ["messages", "scan"]
