"""A chat's older history, from an export file somebody with ``manage_conversations`` brings.

The bot records a chat from the day it joined. What was written before, and
after the recording notice, can come from the chat app's own export
(:mod:`specivo.conversations.exports`). An import is not a second way into the
chat: its messages take the way of the bot's
(:func:`~specivo.conversations.services.ingest.store_history`), so what is
stored already, too old, from before the notice, or from an account that is
not recorded stays out here too. It adds messages and never changes one.

Whom it is for
    Chats of a Telegram source whose id is the file's. A chat that takes no
    messages from its bot (paused, archived, no notice yet) takes no import.
How it runs
    A small file is stored at once, in the caller's transaction, and never
    kept. A larger one waits in ``conv.history_import_files`` for the job,
    which stores :data:`BATCH` messages in each transaction, as whoever asked
    for it, and checks again every time that they still may. Small batches
    leave the chat's lock to the bot in between.
The file
    goes in the transaction that ends the import: done, refused, given up,
    or cancelled (:mod:`~specivo.conversations.services.history_import_rows`).
An erasure
    holds the source and the conversations when it starts and when it ends,
    as every batch here does, so a batch is before it or after it. What is
    before is erased with the rest. Open imports end, so nothing comes after.
    A file that was being uploaded while an erasure ended is refused.

Locks, in this order: the user, the source (shared), the conversation, the
import's row. Never the project's: a project that is being deleted has its
module off, which every batch finds under the conversation's lock.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, exports, ports
from specivo.conversations.exports import ExportMessage, ExportReport
from specivo.conversations.models.conversation import Conversation, MessageKey
from specivo.conversations.models.history_import import RUNNING, HistoryImport, HistoryImportFile
from specivo.conversations.models.source import Source
from specivo.conversations.schemas.history_import import (
    HistoryFileError,
    HistoryImportOut,
    HistoryMessageOut,
    HistoryPersonOut,
    HistoryPreviewOut,
)
from specivo.conversations.schemas.ingest import EventOut
from specivo.conversations.services import (
    chat_notice,
    chat_text,
    erasure,
    erasure_blocks,
    history_import_rows,
    ingest,
    ingest_access,
    retention,
    transcript_parsing,
)
from specivo.conversations.services.ingest_batch import DROPPED
from specivo.conversations.services.source_service import settings_of
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import values_in

if TYPE_CHECKING:
    from specivo.models.user import User

SOURCE_KIND = "telegram"
#: Messages the job stores in one transaction.
BATCH = 100
#: What is stored at once in the request: messages, and bytes of the file.
DIRECT_MESSAGES = 500
DIRECT_BYTES = 1024 * 1024
#: An import that is still open after this ends: its file does not wait for ever.
MAX_AGE = timedelta(hours=24)
SAMPLE = 20
PEOPLE = 200
_KEYS_AT_ONCE = 5000

#: A person who asked not to be recorded and one who was erased look the same to whoever imports.
NOT_RECORDED = "not_recorded"
SKIPPED = "skipped"
_HIDDEN_REASONS = frozenset({erasure_blocks.REASON_DO_NOT_RECORD, erasure_blocks.REASON_ERASED})


@dataclass(frozen=True, slots=True)
class HistoryFile:
    """A file that was read for a caller who might import it, and since when they had it."""

    content: bytes
    report: ExportReport
    since: datetime


class _Place(NamedTuple):
    source: Source
    chat: Conversation


# ---------------------------------------------------------------------------
# Before anything is stored
# ---------------------------------------------------------------------------


async def require_ready(session: AsyncSession, chat: Conversation, actor: User) -> None:
    """Before a file is read: refuse a chat that takes no import now, and an agent whose person may not import.

    The preview has no other check of that person. An import checks all of it again under the locks.
    """
    await access.guard(session, actor, access.MANAGE, chat.project_id, conversation=chat)
    source = await session.get(Source, chat.source_id) if chat.source_id is not None else None
    await _refuse_unready(session, source, chat)


async def read(content: bytes, since: datetime) -> HistoryFile:
    """The file with what is in it, read in a bounded pool; no connection is needed meanwhile."""
    report = await transcript_parsing.run(len(content), partial(exports.scan, content, sample=SAMPLE))
    return HistoryFile(content, report, since)


async def preview(session: AsyncSession, chat: Conversation, file: HistoryFile) -> HistoryPreviewOut:
    """What importing *file* into *chat* would do."""
    report = file.report
    error = _file_error(report, chat)
    if error is not None:
        return HistoryPreviewOut(ok=False, error=error)
    stored_from = await _stored_from(session, chat)
    known = await _known(session, chat, report.ids)
    seconds = stored_from.timestamp() if stored_from is not None else 0
    people = sorted(report.people.values(), key=lambda person: -person.messages)
    return HistoryPreviewOut(
        ok=True,
        messages=report.message_count,
        skipped={code.value: count for code, count in report.skipped.items()},
        first_at=report.first_at,
        last_at=report.last_at,
        already_stored=sum(number in known for number in report.ids),
        stored_from=stored_from,
        too_early=sum(
            at < seconds and number not in known for number, at in zip(report.ids, report.times, strict=True)
        ),
        people_count=len(people),
        people=[HistoryPersonOut(name=chat_text.one_line(p.name, 255), messages=p.messages) for p in people[:PEOPLE]],
        sample=[_shown(message) for message in report.sample],
    )


def _shown(message: ExportMessage) -> HistoryMessageOut:
    return HistoryMessageOut(
        sent_at=message.sent_at,
        sender=chat_text.one_line(message.sender_name, 255),
        text=chat_text.clean_and_cut(message.text)[0],
        is_reply=message.reply_to is not None,
        edited=message.edited_at is not None,
        attachments=[attachment.kind for attachment in message.attachments],
    )


def _file_error(report: ExportReport, chat: Conversation) -> HistoryFileError | None:
    """Why the file cannot be imported into *chat*."""
    if report.error is not None:
        error = report.error
        return HistoryFileError(code=error.code.value, path=error.path, message=error.message)
    if report.chat_id != chat.external_chat_id:
        return HistoryFileError(code="other_chat", path="id", message="The file is the export of another chat")
    return None


async def _stored_from(session: AsyncSession, chat: Conversation) -> datetime | None:
    """The time from which on messages of *chat* are stored now, None: from any time on."""
    source = await session.get_one(Source, chat.source_id)
    notice = chat.first_notice_at if settings_of(source).require_notice else None
    limits = (notice, await retention.floor_without_hold(session, chat), datetime.now(UTC) - ingest.OLDEST)
    return max(limit for limit in limits if limit is not None)


async def _known(session: AsyncSession, chat: Conversation, ids: Sequence[int]) -> set[int]:
    """Those of the message *ids* that were stored once, also when they were deleted since."""
    found: set[int] = set()
    for at in range(0, len(ids), _KEYS_AT_ONCE):
        some = [str(number) for number in ids[at : at + _KEYS_AT_ONCE]]
        rows = await session.scalars(
            select(MessageKey.external_id).where(
                MessageKey.conversation_id == chat.id, values_in(MessageKey.external_id, some)
            )
        )
        found.update(int(external_id) for external_id in rows)
    return found


async def _refuse_unready(session: AsyncSession, source: Source | None, chat: Conversation) -> Source:
    if source is None or source.kind != SOURCE_KIND or chat.external_chat_id is None:
        raise AppError(
            code="history_import_unsupported",
            message=_("Older history can be imported only into a chat that a Telegram bot is connected to."),
            status_code=422,
        )
    paused = ingest_access.pause_of(source, chat)
    if paused is not None:
        raise ingest_access.pause_error(paused)
    if chat_notice.is_missing(chat, required=settings_of(source).require_notice):
        raise AppError(
            code=ingest_access.CODE_NOTICE_REQUIRED,
            message=_("The chat has no recording notice yet, and what was written before it is never stored."),
            status_code=422,
        )
    await erasure.refuse_while_running(session, chat)
    return source


# ---------------------------------------------------------------------------
# Storing
# ---------------------------------------------------------------------------


async def start(session: AsyncSession, chat: Conversation, file: HistoryFile, actor: User) -> HistoryImport:
    """Import a small file now, or keep a larger one for the job (``state`` says which)."""
    await access.guard(session, actor, access.MANAGE, chat.project_id, conversation=chat)
    await _lock_people(session, actor)
    principal = ports.access().principal(actor)
    place = await _open(session, chat, actor)
    if await history_import_rows.is_open(session, chat.id):
        raise AppError(
            code="history_import_running", message=_("Another import of this chat is still running."), status_code=409
        )
    if await erasure.finished_since(session, file.since):
        raise AppError(
            code="erasure_running",
            message=_("A person was erased just now. Export the chat again and use the new file."),
            status_code=409,
        )
    report = file.report
    error = _file_error(report, place.chat)
    if error is not None:
        raise AppError(
            code="history_file_invalid", message=error.message, status_code=422, details=error.model_dump(mode="json")
        )
    row = HistoryImport(
        conversation_id=chat.id,
        entries=report.entries,
        counts={SKIPPED: report.skipped.total()} if report.skipped else {},
        first_at=report.first_at,
        last_at=report.last_at,
        user_id=actor.id,
        through_key=principal is not None,
        api_key_id=principal.api_key_id if principal else None,
        agent_session_id=principal.agent_session_id if principal else None,
        on_behalf_of_id=principal.on_behalf_of_id if principal else None,
        autonomous=bool(principal and principal.autonomous),
    )
    session.add(row)
    await session.flush()
    if report.message_count <= DIRECT_MESSAGES and len(file.content) <= DIRECT_BYTES:
        await _store(session, row, place, list(exports.messages(file.content)), actor)
        await _done(session, row, place, actor)
    else:
        await session.execute(insert(HistoryImportFile).values(import_id=row.id, content=file.content))
    await session.refresh(row)
    return row


async def take(session: AsyncSession, import_id: int, messages: Sequence[ExportMessage], actor: User) -> bool:
    """One transaction of the job: store *messages*, fewer than :data:`BATCH` for the last; whether more are to come."""
    row = await history_import_rows.get(session, import_id)
    chat = await session.get(Conversation, row.conversation_id) if row is not None else None
    if chat is None:
        return False
    await access.guard(session, actor, access.MANAGE, chat.project_id, conversation=chat)
    await _lock_people(session, actor)
    place = await _open(session, chat, actor)
    row = await history_import_rows.locked(session, import_id)
    if row is None:  # an erasure ended it
        return False
    await _store(session, row, place, messages, actor)
    row.state, row.attempts = RUNNING, 0
    if len(messages) < BATCH:
        await _done(session, row, place, actor)
        return False
    await session.flush()
    return True


async def _lock_people(session: AsyncSession, actor: User) -> None:
    """The ids of *actor* and of an agent's person are stored with each batch: neither account goes meanwhile."""
    person = access.acts_for_person(actor)
    await ports.people().lock_users(session, {actor.id} if person is None else {actor.id, person})


async def _open(session: AsyncSession, chat: Conversation, actor: User) -> _Place:
    """The source and the conversation, locked as for a batch of the bot, for somebody who may manage the chat."""
    source = await session.scalar(
        select(Source)
        .where(Source.id == chat.source_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    locked = await access.recheck_under_lock(session, actor, access.MANAGE, chat)
    return _Place(await _refuse_unready(session, source, locked), locked)


async def _store(
    session: AsyncSession, row: HistoryImport, place: _Place, messages: Sequence[ExportMessage], actor: User
) -> None:
    if not messages:
        return
    events = [_event(message) for message in messages]
    results = await ingest.store_history(session, place.source, place.chat, events, actor)
    row.counts = dict(Counter(row.counts) + Counter(_outcomes(results)))
    row.position = messages[-1].index + 1


async def _done(session: AsyncSession, row: HistoryImport, place: _Place, actor: User) -> None:
    row.position = row.entries
    await history_import_rows.end(session, row)
    await access.person_opens(session, actor, access.MANAGE, place.chat)


def _outcomes(results: Iterable[EventOut]) -> Iterator[str]:
    for out in results:
        if out.result != DROPPED or out.reason is None:
            yield out.result
        else:
            yield NOT_RECORDED if out.reason in _HIDDEN_REASONS else out.reason


def _event(message: ExportMessage) -> dict[str, Any]:
    """The message as a bot would send it."""
    event: dict[str, Any] = {
        "type": "message",
        "external_id": message.external_id,
        # As a bot counts: 0, then the milliseconds of the last edit.
        "version": int(message.edited_at.timestamp() * 1000) if message.edited_at else 0,
        "occurred_at": message.sent_at,
        "sender": {
            "external_user_id": message.sender_id,
            "display_name": message.sender_name[:1000] if message.sender_name else None,
        },
        "text": message.text,
        "text_origin": "caption" if message.attachments else "typed",
        "reply_to_external_id": message.reply_to,
        "attachments": [
            {
                "kind": attachment.kind,
                "filename": attachment.filename[:1000] if attachment.filename else None,
                "content_type": attachment.content_type,
                "size": attachment.size,
                "duration_ms": attachment.duration_ms,
            }
            for attachment in message.attachments
        ],
    }
    if message.topic_id is not None:
        event["thread"] = {"external_id": message.topic_id}
    return event


# ---------------------------------------------------------------------------
# The job's side of the file
# ---------------------------------------------------------------------------


class Feed:
    """The messages of a file from an entry on, some at a time, read in the bounded pool."""

    def __init__(self, content: bytes, position: int) -> None:
        self._size = len(content)
        self._messages = (m for m in exports.messages(content) if m.index >= position)

    async def next(self) -> list[ExportMessage]:
        """At most :data:`BATCH` of them; fewer only at the end."""
        return await transcript_parsing.run(self._size, lambda: list(islice(self._messages, BATCH)))


async def feed(session: AsyncSession, row: HistoryImport) -> Feed | None:
    """The rest of the file of *row*; None when there is no file any more."""
    content = await history_import_rows.file_of(session, row.id)
    return None if content is None else Feed(content, row.position)


async def shown_to(session: AsyncSession, chat: Conversation, reader: User) -> HistoryImportOut | None:
    """The chat's last import, for a reader who may start one; None for anybody else."""
    if chat.source_id is None or not await access.may_write(session, reader, chat.project_id, access.MANAGE):
        return None
    return await history_import_rows.latest_out(session, chat.id)
