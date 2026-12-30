"""How the pages of a chat show its messages and facts: formatting only, no reads.

- **Rows**: messages by time. A message opens a *turn* when its speaker,
  thread or local day is another one than the message's before it, or more
  than :data:`TURN_GAP` passed; the speaker is shown at a turn and kept for
  screen readers on its other messages. The first message of a local day
  carries the day.
- **Times** are in the reader's zone.
- **Marks** say what is unusual about a message, in words: known only from an
  imported file (with who imported it, when the reader may see them), edited,
  taken from speech, cut. A mark added here is shown by ``pages/conversations/_message.html``
  without another change.
- All text is plain text: the templates print it escaped, never as Markdown.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.core.i18n import format_date, recipient_timezone
from specivo.core.i18n import gettext as _
from specivo.services.conversation_urls import chat_url
from specivo.web.meeting_view import clock, speaker_hue

if TYPE_CHECKING:
    from datetime import datetime, tzinfo

    from specivo.conversations.schemas.conversation import AttachmentOut, MessageOut
    from specivo.schemas.chat_request import ChatLinkOut
    from specivo.services.chat_pages import Messages

#: After this long a speaker's next message is a turn of its own.
TURN_GAP = timedelta(minutes=10)
#: How much of an answered message its reference shows.
REPLY_CHARS = 120
#: Platforms that do not tell bots about messages deleted in the chat.
SILENT_DELETIONS = frozenset({"telegram"})


@dataclass(frozen=True, slots=True)
class Mark:
    """One thing to know about a message; ``url`` leads to more, ``note`` explains it."""

    code: str
    label: str
    url: str = ""
    note: str = ""


@dataclass(frozen=True, slots=True)
class ReplyRef:
    """The message a message answers; ``number`` is None when it is not recorded."""

    number: int | None
    name: str = ""
    text: str = ""
    url: str = ""
    speaker_id: int | None = None
    imported: bool = False


@dataclass(frozen=True, slots=True)
class FileRow:
    """An attachment: Specivo keeps what is known of the file, not the file."""

    kind: str
    label: str
    name: str
    facts: str
    text: str


@dataclass(frozen=True, slots=True)
class MessageRow:
    message: MessageOut
    name: str
    hue: int
    turn_start: bool
    day: str
    day_iso: str
    time: str
    iso: str
    url: str
    reply: ReplyRef | None
    marks: tuple[Mark, ...]
    files: tuple[FileRow, ...]
    links: tuple[ChatLinkOut, ...]
    thread_id: int | None = None
    thread_size: int = 0

    @property
    def hidden(self) -> bool:
        """Whether the whole text is a placeholder: hidden, deleted or erased."""
        return self.message.deleted or self.message.text in _PLACEHOLDERS


_PLACEHOLDERS = frozenset({conversations.REDACTED_PLACEHOLDER, conversations.ERASED_PLACEHOLDER})


def source_label(kind: str) -> str:
    """The platform of a source, by its name."""
    names = {"telegram": "Telegram", "slack": "Slack", "whatsapp": "WhatsApp", "teams": "Microsoft Teams"}
    return names.get(kind) or (_("E-mail") if kind == "email" else _("Chat"))


def file_size(size: int | None) -> str:
    """``640 KB`` or ``2.4 MB``; "" when the source did not say."""
    if size is None:
        return ""
    if size < 1_000_000:
        return _("%(count)s KB") % {"count": max(round(size / 1000), 1)}
    return _("%(count)s MB") % {"count": f"{size / 1_000_000:.1f}"}


def _file(file: AttachmentOut) -> FileRow:
    labels = {
        "voice": _("Voice message"),
        "audio": _("Audio"),
        "video": _("Video"),
        "photo": _("Photo"),
        "document": _("File"),
        "sticker": _("Sticker"),
    }
    facts = [clock(file.duration_ms), file_size(file.size)]
    return FileRow(
        kind=file.kind,
        label=labels.get(file.kind, _("Attachment")),
        name=file.filename or "",
        facts=", ".join(fact for fact in facts if fact),
        text=file.text or "",
    )


def _name(message: MessageOut) -> str:
    if message.speaker_name or message.speaker:
        return message.speaker_name or message.speaker or ""
    return _("System message") if message.text_origin == "system" else _("Unknown sender")


def _excerpt(message: MessageOut) -> str:
    """The first words of a message; of one without text, what was attached."""
    text = " ".join(message.text.split())
    if not text and message.attachments:
        text = _file(message.attachments[0]).label
    return text if len(text) <= REPLY_CHARS else text[: REPLY_CHARS - 1].rstrip() + "…"


def _from_file(message: MessageOut) -> Mark:
    """Only an export file says so. An importer the reader may not see has no id and is not named."""
    by = message.imported_by
    if by is not None and by.id is not None:
        label = _("From an imported file, imported by %(name)s") % {"name": by.name}
    else:
        label = _("From an imported file")
    return Mark("file", label, note=_("Somebody imported it; the chat itself has not confirmed it"))


def _marks(message: MessageOut, chat_path: str) -> tuple[Mark, ...]:
    if message.deleted:
        return ()
    marks = []
    if message.imported:
        marks.append(_from_file(message))
    if message.edited:
        marks.append(Mark("edited", _("Edited"), f"{chat_path}?tab=history&message={message.number}"))
    if message.text_origin == "transcription":
        marks.append(Mark("transcribed", _("Transcribed from speech")))
    if message.truncated:
        marks.append(Mark("cut", _("Cut: longer than 10,000 characters")))
    return tuple(marks)


@dataclass(frozen=True, slots=True)
class ChatPlace:
    """The chat whose messages are shown, and the reader's zone."""

    project_key: str
    number: int
    timezone: str | None

    @property
    def path(self) -> str:
        return chat_url(self.project_key, self.number)

    def message_url(self, number: int) -> str:
        return chat_url(self.project_key, self.number, number)

    def thread_url(self, thread_id: int) -> str:
        return chat_url(self.project_key, self.number, thread=thread_id)


def _reply(message: MessageOut, found: Messages, place: ChatPlace) -> ReplyRef | None:
    if not message.is_reply:
        return None
    target = found.window.answered.get(message.reply_to_number or 0)
    if target is None:
        return ReplyRef(None)
    return ReplyRef(
        number=target.number,
        name=_name(target),
        text=_excerpt(target),
        url=place.message_url(target.number),
        speaker_id=target.speaker_id,
        imported=target.imported and not target.deleted,
    )


def _same_turn(message: MessageOut, before: MessageOut, zone: tzinfo) -> bool:
    return (
        message.speaker_id is not None
        and message.speaker_id == before.speaker_id
        and _thread(message) == _thread(before)
        and _day(message.occurred_at, zone) == _day(before.occurred_at, zone)
        and message.occurred_at - before.occurred_at <= TURN_GAP
    )


def _thread(message: MessageOut) -> int | None:
    return message.thread.id if message.thread is not None else None


def _day(at: datetime, zone: tzinfo) -> str:
    return at.astimezone(zone).date().isoformat()


def message_rows(found: Messages, place: ChatPlace, *, days: bool = True, turns: bool = True) -> list[MessageRow]:
    """The window's messages as rows; without *turns* each opens one (what lies between them is not shown)."""
    zone = recipient_timezone(place.timezone)
    rows: list[MessageRow] = []
    before: MessageOut | None = None
    for message in found.window.items:
        same = before is not None and turns and _same_turn(message, before, zone)
        day = _day(message.occurred_at, zone)
        new_day = days and (before is None or _day(before.occurred_at, zone) != day)
        thread_id = _thread(message)
        local = message.occurred_at.astimezone(zone)
        rows.append(
            MessageRow(
                message=message,
                name=_name(message),
                hue=speaker_hue(message.speaker_id),
                turn_start=not same,
                day=format_date(local, "yMMMEd") if new_day else "",
                day_iso=day,
                time=local.strftime("%H:%M"),
                iso=message.occurred_at.isoformat(),
                url=place.message_url(message.number),
                reply=_reply(message, found, place),
                marks=_marks(message, place.path),
                files=tuple(_file(file) for file in message.attachments),
                links=tuple(found.links.get(message.number, ())),
                thread_id=thread_id,
                thread_size=found.window.thread_sizes.get(thread_id, 0) if thread_id is not None else 0,
            )
        )
        before = message
    return rows
