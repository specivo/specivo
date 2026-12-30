"""A ``message`` event: a new message, or a higher version of one that is stored.

An edit is the message's whole state, so everything but the time it was sent
follows it: text, attachments, thread, answered message, sender. When its
words changed, the history gets one ``edit_text`` row with the old and the
new text, the source's version and the account that sent it; a change of the
attachments is only noted there (``details.attachments``), not kept. Another
sender gives a ``change_speaker`` row. When the source sends a message that
only a file had, one row says so, without what the file said: nobody in the
chat wrote that.

An export file edits nothing. A message known only from a file is what
somebody brought, so the first word of the source about it counts, whatever
the versions say (:func:`_claim`): it updates the message, or, when the
sender or the time is another, it is another message, and the one from the
file goes. Without that, a file could keep messages from being recorded that
nobody has written yet. What somebody deleted or hid here stays so, but only
that message: another one with its id is stored. A message of a file that is
kept out for this reason is audited.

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
from specivo.conversations.models.passage import STATE_LIVE, Passage, Speaker
from specivo.conversations.schemas.ingest import EventOut, MessageEvent
from specivo.conversations.services import (
    chat_notice,
    chat_text,
    conversation_service,
    ingest_changes,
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
#: A file has whole seconds.
_SAME_TIME = timedelta(seconds=1)
#: How the id of a sender begins that is a chat, not a person.
_CHAT_ID = "-"


async def store(batch: Batch, out: EventOut, event: MessageEvent) -> EventOut:
    if batch.floor is not None and event.occurred_at < batch.floor:
        return dropped(out, REASON_TOO_OLD)
    key = batch.keys.get(event.external_id)
    if key is None:
        return await _new(batch, out, event)
    out.number = key.number
    if key.imported and not batch.imported:
        return await _claim(batch, out, event, key)
    if key.state != STATE_LIVE:
        return dropped(out, REASON_DELETED)
    if batch.imported:  # the chat's own account of a message counts, not a file's
        out.result = DUPLICATE
        return out
    if event.version <= key.version:
        out.result = DUPLICATE if event.version == key.version else STALE
        return out
    return await _update(batch, out, event, key)


async def _claim(batch: Batch, out: EventOut, event: MessageEvent, key: Key) -> EventOut:
    """The source's first word about a message that a file brought; see the module docstring."""
    passage = await passage_of(batch, key)
    closed = key.state != STATE_LIVE or key.number in batch.redacted
    if await _is_same(batch, key, passage, event, loosely=closed):
        if key.state != STATE_LIVE:
            return await _keep_deleted(batch, out, event, key)
        out = await _update(batch, out, event, key)
        if passage is not None and out.result == UPDATED:
            batch.claimed.append(passage.number)
            if event.version > 0:
                batch.claimed_by_edit.add(passage.number)
        return out
    if passage is not None:
        await _set_aside(batch, passage, event, key)
    if chat_notice.is_untold(batch, event.occurred_at):
        await ingest_changes.close_for_good(batch, event.external_id)
        return dropped(out, chat_notice.REASON_BEFORE_NOTICE)
    out = await _new(batch, out, event, replaces=True)
    if closed and key.number is not None and out.number is not None:
        batch.replaced[key.number] = out.number
    return out


async def _keep_deleted(batch: Batch, out: EventOut, event: MessageEvent, key: Key) -> EventOut:
    """Somebody deleted the message here before the source sent it: it does not come back."""
    if key.number is not None:
        batch.kept_deleted.add(key.number)
    passage = await passage_of(batch, key)
    if passage is not None:
        await ingest_changes.put_aside(batch, passage, key)
    await ingest_changes.close_for_good(batch, event.external_id)
    return dropped(out, REASON_DELETED)


async def _is_same(
    batch: Batch, key: Key, passage: Passage | None, event: MessageEvent, *, loosely: bool = False
) -> bool:
    """Whether the message from the file has the time and the sender of *event*, as far as both are known.

    *loosely*: also if one names a person and the other a chat. The app's export and a bot can name one sender
    in these two ways (an anonymous administrator, a post of a channel), and hidden words must not come back.
    """
    if passage is None:  # its month is gone, but the key knows the time
        return key.passage_id is None or abs(timestamp_of(key.passage_id) - event.occurred_at) < _SAME_TIME
    if abs(passage.occurred_at - event.occurred_at) >= _SAME_TIME:
        return False
    speaker = await batch.session.get(Speaker, passage.speaker_id) if passage.speaker_id is not None else None
    if event.sender is None or speaker is None or speaker.external_user_id is None:
        return True
    sent, kept = event.sender.external_user_id, speaker.external_user_id
    return sent == kept or (loosely and sent.startswith(_CHAT_ID) != kept.startswith(_CHAT_ID))


async def _set_aside(batch: Batch, passage: Passage, event: MessageEvent, key: Key) -> None:
    """Make room for the source's message: the one from the file is taken out, if it is still there.

    It keeps a closed key of its own, and its answers go to the real one.
    """
    chat = batch.conversation
    if key.state == STATE_LIVE:
        # What a person hid stays readable for those who may read hidden words, whatever the source's setting.
        await ingest_changes.take_out(batch, passage, keep=passage.number in batch.redacted)
    await ingest_changes.put_aside(batch, passage, key)
    since = min(passage.occurred_at, event.occurred_at) - REPLY_SKEW
    await batch.session.execute(
        update(Passage)
        .where(
            Passage.kind == chat.kind,
            Passage.id >= id_lower_bound(since),
            Passage.conversation_id == chat.id,
            Passage.reply_to_external_id == event.external_id,
        )
        .values(reply_to_number=None, updated_at=Passage.updated_at)
        .execution_options(synchronize_session=False)
    )


async def _new(batch: Batch, out: EventOut, event: MessageEvent, *, replaces: bool = False) -> EventOut:
    """Store the message; *replaces*: its id is known, of a message that was taken out."""
    session, chat = batch.session, batch.conversation
    number = await conversation_service.take_numbers(session, chat, 1)
    speaker_id = await _speaker(batch, event)
    thread_id = await thread_of(batch, event.thread)
    text, truncated = chat_text.clean_and_cut(event.text)
    passage_id = uuid7_at(event.occurred_at)
    key = Key(passage_id, number, event.version, STATE_LIVE, batch.imported)
    if replaces:
        values = {"passage_id": passage_id, "number": number, "version": event.version, "state": STATE_LIVE}
        await set_key(batch, event.external_id, **values, imported=False, marked=False)
    else:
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
    if key.imported:  # the words are the source's from here on
        passage.ingest_batch_id = batch.batch_id
    old_speaker_id, passage.speaker_id = passage.speaker_id, await _speaker(batch, event, passage)
    old_thread_id, passage.thread_id = passage.thread_id, await thread_of(batch, event.thread)
    if passage.reply_to_external_id != event.reply_to_external_id:
        passage.reply_to_external_id, passage.reply_to_number = event.reply_to_external_id, None
    await session.flush()
    await set_key(batch, event.external_id, version=event.version, imported=False)
    reworded = passage.text != old_text or files_changed
    if key.imported:
        if reworded or passage.speaker_id != old_speaker_id:
            await _record_claim(batch, passage, old_text)
    else:
        await _record_change(batch, passage, old_text, old_speaker_id, files_changed=files_changed)
    if reworded or (passage.speaker_id, passage.thread_id) != (old_speaker_id, old_thread_id):
        batch.changed.append(IngestedMessage.of(passage))
    batch.keys[event.external_id] = replace(key, version=event.version, imported=False)
    batch.updated.append(IngestedMessage.of(passage))
    if event.reply_to_external_id is not None:
        batch.reply_ids.add(event.reply_to_external_id)
    out.result, out.truncated = UPDATED, passage.truncated
    return out


async def _speaker(batch: Batch, event: MessageEvent, edited: Passage | None = None) -> int | None:
    if event.sender is None:  # a system message, or one of nobody known, whomever a file named
        return None
    if edited is not None:
        retired = batch.retired.get(event.sender.external_user_id, ())
        if any(edited.speaker_id == former.speaker_id for former in retired):
            return edited.speaker_id  # written before the account's link changed, and still by that person
    return await speaker_of(batch, event.sender, event.occurred_at, wrote=True)


async def _record_change(
    batch: Batch, passage: Passage, old_text: str, old_speaker_id: int | None, *, files_changed: bool
) -> None:
    if passage.text != old_text or files_changed:
        await _record_edit(batch, passage, old_text, files_changed=files_changed)
    if passage.speaker_id != old_speaker_id:
        await _record_sender(batch, passage, old_speaker_id)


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


async def _record_claim(batch: Batch, passage: Passage, old_text: str) -> None:
    passage_revisions.record(
        batch.session,
        batch.conversation,
        batch.actor,
        "edit_text",
        at=timestamp_of(passage.id),
        passage_number=passage.number,
        details={"origin": "source", "source_version": passage.source_version, "replaced_import": True},
    )
    await batch.session.flush()
    if passage.text != old_text:
        await passage_hooks.on_edit(batch.session, passage.id, old_text, passage.text)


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
