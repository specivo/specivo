"""A ``message`` event: a new message, or a higher version of one that is stored.

An edit is the message's whole state, so everything but the time it was sent
follows it: text, attachments, thread, answered message, sender. When its
words changed, the history gets one ``edit_text`` row with the old and the
new text, the source's version and the account that sent it; a change of the
attachments is only noted there (``details.attachments``), not kept. Another
sender gives a ``change_speaker`` row.

A message with a redaction, of a span or of all of it, takes no edit: it
could bring the hidden words back. It is ``dropped``, and audited.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

from sqlalchemy import update

from specivo.conversations.ids import id_lower_bound, timestamp_of, uuid7_at
from specivo.conversations.models.conversation import MessageKey
from specivo.conversations.models.passage import STATE_LIVE, Passage
from specivo.conversations.schemas.ingest import EventOut, MessageEvent
from specivo.conversations.services import (
    chat_text,
    conversation_service,
    message_attachments,
    passage_hooks,
    passage_revisions,
)
from specivo.conversations.services.ingest_batch import (
    DUPLICATE,
    REASON_DELETED,
    REASON_EXPIRED,
    REASON_REDACTED,
    REASON_TOO_OLD,
    STALE,
    STORED,
    UPDATED,
    Batch,
    Key,
    add_key,
    dropped,
    passage_of,
    set_key,
    speaker_of,
    thread_of,
)
from specivo.conversations.services.ingest_hooks import IngestedMessage

#: How much earlier than the message it answers an answer may claim to be.
REPLY_SKEW = timedelta(days=1)


async def store(batch: Batch, out: EventOut, event: MessageEvent) -> EventOut:
    if batch.floor is not None and event.occurred_at < batch.floor:
        return dropped(out, REASON_TOO_OLD)
    key = batch.keys.get(event.external_id)
    if key is None:
        return await _new(batch, out, event)
    out.number = key.number
    if key.state != STATE_LIVE:
        return dropped(out, REASON_DELETED)
    if event.version <= key.version:
        out.result = DUPLICATE if event.version == key.version else STALE
        return out
    return await _update(batch, out, event, key)


async def _new(batch: Batch, out: EventOut, event: MessageEvent) -> EventOut:
    session, chat = batch.session, batch.conversation
    number = await conversation_service.take_numbers(session, chat, 1)
    speaker_id = await _speaker(batch, event)
    thread_id = await thread_of(batch, event.thread)
    text, truncated = chat_text.clean_and_cut(event.text)
    passage_id = uuid7_at(event.occurred_at)
    key = Key(passage_id, number, event.version, STATE_LIVE)
    await add_key(batch, event.external_id, key)
    passage = Passage(
        id=passage_id,
        kind=chat.kind,
        conversation_id=chat.id,
        project_id=chat.project_id,
        number=number,
        speaker_id=speaker_id,
        thread_id=thread_id,
        occurred_at=event.occurred_at,
        text_origin=event.text_origin,
        external_id=event.external_id,
        source_version=event.version,
        reply_to_external_id=event.reply_to_external_id,
        truncated=truncated,
        ingest_batch_id=batch.batch_id,
        text=text,
    )
    session.add(passage)
    await session.flush()
    if event.attachments and await message_attachments.add(session, passage, event.attachments):
        passage.truncated = truncated = True
        await session.flush()
    batch.keys[event.external_id] = key
    batch.stored.append(IngestedMessage.of(passage))
    batch.reply_ids.add(event.external_id)
    if event.reply_to_external_id is not None:
        batch.reply_ids.add(event.reply_to_external_id)
    out.result, out.number, out.truncated = STORED, number, truncated
    return out


async def _update(batch: Batch, out: EventOut, event: MessageEvent, key: Key) -> EventOut:
    session = batch.session
    if key.number is not None and key.number in batch.redacted:
        batch.suppressed.add(key.number)
        return dropped(out, REASON_REDACTED)
    passage = await passage_of(batch, key)
    if passage is None:
        return dropped(out, REASON_EXPIRED)
    old_text = passage.text
    passage.text, text_cut = chat_text.clean_and_cut(event.text)
    files_changed, file_cut = await message_attachments.replace(session, passage, event.attachments)
    passage.truncated = text_cut or file_cut
    passage.text_origin, passage.source_version = event.text_origin, event.version
    old_speaker_id, passage.speaker_id = passage.speaker_id, await _speaker(batch, event, passage)
    old_thread_id, passage.thread_id = passage.thread_id, await thread_of(batch, event.thread)
    if passage.reply_to_external_id != event.reply_to_external_id:
        passage.reply_to_external_id, passage.reply_to_number = event.reply_to_external_id, None
    await session.flush()
    await set_key(batch, event.external_id, version=event.version)
    reworded = passage.text != old_text or files_changed
    if reworded:
        await _record_edit(batch, passage, old_text, files_changed=files_changed)
    if reworded or (passage.speaker_id, passage.thread_id) != (old_speaker_id, old_thread_id):
        batch.changed.append(IngestedMessage.of(passage))
    if passage.speaker_id != old_speaker_id:
        await _record_sender(batch, passage, old_speaker_id)
    batch.keys[event.external_id] = replace(key, version=event.version)
    batch.updated.append(IngestedMessage.of(passage))
    if event.reply_to_external_id is not None:
        batch.reply_ids.add(event.reply_to_external_id)
    out.result, out.truncated = UPDATED, passage.truncated
    return out


async def _speaker(batch: Batch, event: MessageEvent, edited: Passage | None = None) -> int | None:
    if event.sender is None:  # a system message
        return None
    if edited is not None:
        retired = batch.retired.get(event.sender.external_user_id, ())
        if any(edited.speaker_id == former.speaker_id for former in retired):
            return edited.speaker_id  # written before the account's link changed, and still by that person
    return await speaker_of(batch, event.sender, event.occurred_at, wrote=True)


async def _record_edit(batch: Batch, passage: Passage, old_text: str, *, files_changed: bool) -> None:
    session = batch.session
    details: dict[str, Any] = {"origin": "source", "source_version": passage.source_version}
    if files_changed:
        details["attachments"] = True
    edited = passage.text != old_text
    passage_revisions.record(
        session,
        batch.conversation,
        batch.actor,
        "edit_text",
        at=timestamp_of(passage.id),
        passage_number=passage.number,
        old_text=old_text if edited else None,
        new_text=passage.text if edited else None,
        details=details,
    )
    await session.flush()
    if edited:
        await passage_hooks.on_edit(session, passage.id, old_text, passage.text)


async def _record_sender(batch: Batch, passage: Passage, old_speaker_id: int | None) -> None:
    passage_revisions.record(
        batch.session,
        batch.conversation,
        batch.actor,
        "change_speaker",
        at=timestamp_of(passage.id),
        passage_number=passage.number,
        old_speaker_id=old_speaker_id,
        new_speaker_id=passage.speaker_id,
        details={"origin": "source", "source_version": passage.source_version},
    )
    await batch.session.flush()


async def connect_replies(batch: Batch) -> None:
    """Give the number of the answered message to every answer this batch brought or was waited for by."""
    if not batch.reply_ids:
        return
    chat = batch.conversation
    # An answer is not older than its message, so only the months from the oldest message on are searched.
    since = min(m.occurred_at for m in (*batch.stored, *batch.updated)) - REPLY_SKEW
    await batch.session.execute(
        update(Passage)
        .where(
            Passage.kind == chat.kind,
            Passage.id >= id_lower_bound(since),
            Passage.conversation_id == chat.id,
            Passage.reply_to_external_id.in_(sorted(batch.reply_ids)),
            Passage.reply_to_number.is_(None),
            MessageKey.conversation_id == chat.id,
            MessageKey.external_id == Passage.reply_to_external_id,
            MessageKey.number.is_not(None),
        )
        .values(reply_to_number=MessageKey.number, updated_at=Passage.updated_at)
        .execution_options(synchronize_session=False)
    )
