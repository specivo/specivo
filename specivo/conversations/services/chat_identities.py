"""What a batch of messages says about the accounts that sent them, and who those accounts are.

Runs once per batch, after its events, with a number of statements that does
not depend on how many accounts there are:

1. **The accounts** (``conv.identities``) get the names sent last, by the
   events' own times, so batches may come in any order; an export file only names
   accounts that have no name yet. A speaker whose name
   changed gets the new one. Names are shown and never decide who somebody is.
2. **The speakers nobody mapped yet** are mapped (``auto``): to the user of a
   verified link (not by an export file alone: the user proved whose account it
   is, not that it wrote what the file says), else to the external participant the project remembers
   (:mod:`~specivo.conversations.services.speaker_memory`), else not at all.
   There is no matching by name: anybody can take a colleague's name and login.
3. **Members**: an active user with a verified link who wrote a message
   (:mod:`~specivo.conversations.services.chat_members`).

The caller holds the source and the conversation. A user's row normally comes
before both, so it is taken here only if that needs no waiting; a user being
deleted right now is left out, and the next batch looks again.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import case, false, func, select
from sqlalchemy.dialects.postgresql import insert

from specivo.conversations import ports
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import MAPPED_AUTO, Speaker, normalize_label
from specivo.conversations.policy import policy_for
from specivo.conversations.ports import PersonKey
from specivo.conversations.services import chat_members, speaker_memory
from specivo.conversations.services.ingest_batch import Batch


class _Known(NamedTuple):
    """An account as stored now: the name to show and the user it is verified to be."""

    name: str | None
    user_id: int | None


async def settle(batch: Batch) -> None:
    """See the module docstring."""
    if not batch.seen:
        return
    known = await _store_accounts(batch)
    linked = {uid for account in known.values() if (uid := account.user_id) is not None}
    alive = await ports.people().lock_users(batch.session, linked, wait=False) if linked else set()
    if await _update_speakers(batch, known, alive):
        policy = policy_for(batch.conversation.kind)
        owner = await policy.owner(batch.session, batch.conversation)
        await policy.announce_speakers(batch.session, owner, batch.actor)
    if batch.imported:  # what a file says about who wrote must not let anybody into the chat
        return
    writers = {uid for account, seen in batch.seen.items() if seen.wrote and (uid := known[account].user_id) in alive}
    if writers:
        active = await ports.people().listable_user_ids(batch.session, (), {uid for uid in writers if uid is not None})
        await chat_members.add_verified(batch.session, batch.conversation, active, batch.actor)


async def _store_accounts(batch: Batch) -> dict[str, _Known]:
    """Add or refresh the accounts of the batch; how each is known now.

    In the order of their ids: batches of two chats that name the same accounts wait for each other.
    """
    stmt = insert(ChatIdentity).values(
        [
            {
                "source_id": batch.source.id,
                "external_user_id": account,
                "display_name": seen.display_name,
                "username": seen.username,
                "first_seen_at": seen.first,
                # The source has not seen it yet: a name it sends replaces the file's, also with an older message.
                "last_seen_at": batch.oldest if batch.imported else seen.last,
            }
            for account, seen in sorted(batch.seen.items())
        ]
    )
    sent = stmt.excluded
    # The accounts are those of every chat of the source: a file somebody brought to one of them renames nobody.
    newer = false() if batch.imported else sent.last_seen_at >= ChatIdentity.last_seen_at
    names = {
        name: case(
            (newer, func.coalesce(sent[name], getattr(ChatIdentity, name))),
            else_=func.coalesce(getattr(ChatIdentity, name), sent[name]),
        )
        for name in ("display_name", "username")
    }
    rows = await batch.session.execute(
        stmt.on_conflict_do_update(
            constraint="identities_pkey",
            set_={
                **names,
                "first_seen_at": func.least(ChatIdentity.first_seen_at, sent.first_seen_at),
                "last_seen_at": func.greatest(ChatIdentity.last_seen_at, sent.last_seen_at),
            },
        ).returning(
            ChatIdentity.external_user_id, ChatIdentity.display_name, ChatIdentity.username, ChatIdentity.user_id
        )
    )
    return {account: _Known(display or username, user_id) for account, display, username, user_id in rows}


async def _update_speakers(batch: Batch, known: dict[str, _Known], alive: set[int]) -> bool:
    """Rename and map the speakers of the batch's accounts, and mark the bots; whether a name or mapping changed."""
    speakers = [batch.speakers[account] for account in known]
    stale = [
        s.speaker_id
        for s, account, sent in zip(speakers, known.values(), (batch.seen[name] for name in known), strict=True)
        if not s.mapped or account.name not in (None, s.label) or (sent.is_bot and not s.is_bot)
    ]
    if not stale:
        return False
    # The delete of a user holds speakers and then asks for the accounts, which this batch holds: a speaker it
    # holds is left to the next batch.
    rows = list(
        await batch.session.scalars(
            select(Speaker)
            .where(Speaker.id.in_(stale))
            .order_by(Speaker.id)
            .with_for_update(key_share=True, skip_locked=True)
        )
    )
    renamed = _rename(rows, known)
    for speaker in rows:  # an export file does not say who is a bot
        speaker.is_bot = speaker.is_bot or batch.seen[speaker.external_user_id or ""].is_bot
    mapped = await _map(batch, [s for s in rows if s.mapped_by is None], known, alive)
    await batch.session.flush()
    return renamed or mapped


def _rename(speakers: Sequence[Speaker], known: dict[str, _Known]) -> bool:
    """Give each speaker the name its account has now; whether one changed."""
    changed = False
    for speaker in speakers:
        name = known[speaker.external_user_id or ""].name
        if name is not None and name != speaker.label:
            speaker.label, speaker.label_normalized = name, normalize_label(name)
            changed = True
    return changed


async def _map(batch: Batch, speakers: Sequence[Speaker], known: dict[str, _Known], alive: set[int]) -> bool:
    """Map those of *speakers*, whom nobody mapped yet, that are known; whether there was one."""
    people = await _people_of(batch, speakers, known, alive)
    for speaker in speakers:
        if speaker.id in people:
            kind, person_id = people[speaker.id]
            speaker.user_id = person_id if kind == "user" else None
            speaker.external_participant_id = person_id if kind == "external" else None
            speaker.mapped_by = MAPPED_AUTO
    return bool(people)


async def _people_of(
    batch: Batch, speakers: Sequence[Speaker], known: dict[str, _Known], alive: set[int]
) -> dict[int, PersonKey]:
    """Who each of *speakers* is: the verified user, else whom the project remembers."""
    found: dict[int, PersonKey] = {}
    for speaker in speakers:
        user_id = known[speaker.external_user_id or ""].user_id
        if user_id is not None and user_id in alive and not batch.imported:
            found[speaker.id] = ("user", user_id)
    rest = [s for s in speakers if known[s.external_user_id or ""].user_id is None]
    remembered = await speaker_memory.recall(batch.session, batch.conversation, rest) if rest else {}
    guests = {key[1] for key in remembered.values() if key[0] == "external"}
    if guests:
        # Held until the end, so that nobody deletes the person while the speaker is given their id.
        there = await ports.people().hold_externals(batch.session, batch.conversation.project_id, guests)
        found |= {sid: key for sid, key in remembered.items() if key[0] == "external" and key[1] in there}
    return found
