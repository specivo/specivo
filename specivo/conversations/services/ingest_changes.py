"""The events that are no message: a deletion, a reaction, somebody who joined or left.

- ``delete``: the stored message is purged or hidden, as the source's setting
  ``on_source_delete`` says (:mod:`~specivo.conversations.services.message_deletion`).
  One that comes before its message is remembered (``stored``), so the
  message is ``dropped`` when it arrives.
- ``reaction``: added or taken back per account and emoji; the later of two
  events counts. A reaction to a message the chat does not have is
  ``dropped`` (``unknown_message``).
- ``member``: when the account last joined and last left, kept on its
  speaker. Nothing is added to the messages.
"""

from __future__ import annotations

from dataclasses import replace

from sqlalchemy import or_, update

from specivo.conversations.models.passage import STATE_DELETED, STATE_LIVE, Passage, Speaker
from specivo.conversations.policy import policy_for
from specivo.conversations.schemas.ingest import DeleteEvent, EventOut, MemberEvent, ReactionEvent
from specivo.conversations.services import message_deletion, message_reactions
from specivo.conversations.services.ingest_batch import (
    DUPLICATE,
    REASON_DELETED,
    REASON_EXPIRED,
    REASON_UNKNOWN,
    STALE,
    STORED,
    UPDATED,
    Batch,
    Key,
    Reaction,
    add_key,
    dropped,
    passage_of,
    set_key,
    speaker_of,
)
from specivo.conversations.services.ingest_hooks import IngestedMessage
from specivo.conversations.services.source_service import settings_of


async def delete(batch: Batch, out: EventOut, event: DeleteEvent) -> EventOut:
    session, chat = batch.session, batch.conversation
    key = batch.keys.get(event.external_id)
    if key is None:
        gone = Key(None, None, 0, STATE_DELETED)
        await add_key(batch, event.external_id, gone)
        batch.keys[event.external_id] = gone
        out.result = STORED
        return out
    out.number = key.number
    if key.imported:
        return await _delete_imported(batch, out, event, key)
    if key.state != STATE_LIVE:
        out.result = DUPLICATE
        return out
    passage = await passage_of(batch, key)
    if passage is None:
        await message_deletion.close_key(session, chat, event.external_id)
    else:
        await take_out(batch, passage)
    batch.keys[event.external_id] = replace(key, state=STATE_DELETED)
    out.result = UPDATED
    return out


async def _delete_imported(batch: Batch, out: EventOut, event: DeleteEvent, key: Key) -> EventOut:
    """The source deleted a message that it never sent: what the file says of it goes, and it does not come back."""
    out.result = UPDATED if key.state == STATE_LIVE else DUPLICATE
    passage = await passage_of(batch, key)
    if passage is not None:
        if key.state == STATE_LIVE:
            await take_out(batch, passage)
        await put_aside(batch, passage, key)
    await close_for_good(batch, event.external_id)
    return out


async def put_aside(batch: Batch, passage: Passage, key: Key) -> None:
    """Give a message from a file, which is hidden or deleted, a closed key of its own instead of *key*.

    Its id at the source is free then, and it stays marked as what only a file said, also in a request that a
    person made of it.
    """
    passage.external_id = f"file:{passage.number}"
    await batch.session.flush()
    aside = Key(passage.id, passage.number, 0, STATE_DELETED, imported=True, marked=key.marked)
    await add_key(batch, passage.external_id, aside)


async def close_for_good(batch: Batch, external_id: str) -> None:
    """No message with this id is taken any more, and none that is stored has it."""
    closed = {"passage_id": None, "number": None, "version": 0, "state": STATE_DELETED}
    await set_key(batch, external_id, **closed, imported=False, marked=False)
    batch.keys[external_id] = Key(None, None, 0, STATE_DELETED)


async def take_out(batch: Batch, passage: Passage, *, keep: bool = False) -> None:
    """Purge or hide a message because of what the source said, as the source's setting and a legal hold want it.

    *keep*: only hide it, whatever the setting.
    """
    session, chat = batch.session, batch.conversation
    if keep or message_deletion.at_source(chat, settings_of(batch.source).on_source_delete) == message_deletion.HIDE:
        owner = await policy_for(chat.kind).owner(session, chat)
        await message_deletion.hide(session, chat, owner, passage, batch.actor)
        batch.changed.append(IngestedMessage.of(passage))
        batch.deleted.append(passage.number)
    else:
        await message_deletion.purge(session, chat, passage, batch.actor, message_deletion.BY_SOURCE)
        batch.removed.append(IngestedMessage.of(passage))
        batch.deleted.append(passage.number)


async def react(batch: Batch, out: EventOut, event: ReactionEvent) -> EventOut:
    key = batch.keys.get(event.external_id)
    if key is None:
        return dropped(out, REASON_UNKNOWN)
    out.number = key.number
    if key.state != STATE_LIVE:
        return dropped(out, REASON_DELETED)
    passage = await passage_of(batch, key)
    if passage is None:
        return dropped(out, REASON_EXPIRED)
    retired = [former.speaker_id for former in batch.retired.get(event.sender.external_user_id, ())]
    speaker_id = None
    if retired:
        speaker_id = await message_reactions.reacted(batch.session, passage, retired, event.emoji, event.occurred_at)
    if speaker_id is None:
        speaker_id = await speaker_of(batch, event.sender, event.occurred_at)
    changed = await message_reactions.react(
        batch.session, passage, speaker_id, event.emoji, active=event.action == "add", at=event.occurred_at
    )
    if changed and event.action == "add":
        batch.reactions.append(Reaction(passage.number, speaker_id, event.occurred_at))
    out.result = STALE if changed is None else UPDATED if changed else DUPLICATE
    return out


async def member(batch: Batch, out: EventOut, event: MemberEvent) -> EventOut:
    """Each time only moves forward, so the events give the same state in any order."""
    speaker_id = await speaker_of(batch, event.sender, event.occurred_at)
    column = Speaker.joined_at if event.action == "joined" else Speaker.left_at
    moved = await batch.session.scalar(
        update(Speaker)
        .where(Speaker.id == speaker_id, or_(column.is_(None), column < event.occurred_at))
        .values({column.key: event.occurred_at})
        .returning(Speaker.id)
        .execution_options(synchronize_session=False)
    )
    out.result = DUPLICATE if moved is None else UPDATED
    return out
