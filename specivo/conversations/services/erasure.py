"""Erasing a person: the request, and the steps of the job that carries it out.

1. :func:`open_request` stores who is to be erased, by ids. Nothing changes yet.
2. :func:`confirm` starts it, all or nothing: it is refused while any of the
   conversations is under a legal hold. From then on nothing the picked
   accounts send is stored (``erasure_blocks``), none of the conversations can
   be held (:func:`is_running`), and no transcript is imported into them.
3. The job takes one conversation after the other, in batches: core calls
   :func:`lock_part`, :func:`next_numbers`, replaces the copies of the words in
   issues, then :func:`erase`, and commits. What still has words is what is
   left, so a job that was interrupted goes on where it stopped.
   :func:`close_part` then takes the person's name and account out of the
   conversation.
4. :func:`finish` looks once more for conversations that came up meanwhile,
   and removes the accounts and what projects remember of them. An account
   that asked not to be recorded, or whose request says so, stays blocked.

What stays: that something was said, when, by "Erased person", and its number.
Other people's messages are not changed, also where they name the person. A
passage of somebody else into which the person's words were merged is listed
(``merged_numbers``), since nobody can say which of its words are whose. So is
one somebody gave to another speaker (``given_away``): that is how a wrong
speaker is corrected, so the words are taken for the other one's.

Locks, in this order: a meeting, its conversation, the request's row for it.
:func:`confirm` and :func:`finish` lock the sources first, against ingest and
imports of older history. An import that is open then may hold the person's
messages in its file, so it ends there and the file goes
(:func:`~specivo.conversations.services.history_import_rows.cancel`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access
from specivo.conversations.models.conversation import FACT_TITLE_ERASED, KIND_CHAT, STATUS_ARCHIVED, Conversation
from specivo.conversations.models.erasure import (
    DONE,
    FAILED,
    PREVIEW,
    RUNNING,
    ErasureBlock,
    ErasureConversation,
    ErasureRequest,
)
from specivo.conversations.models.identity import ChatIdentity, IdentityMemory
from specivo.conversations.models.message import PassageReaction
from specivo.conversations.models.passage import (
    ERASED_PERSON,
    ERASED_PLACEHOLDER,
    Passage,
    PassageRevision,
    Speaker,
    normalize_label,
)
from specivo.conversations.models.request import MESSAGE_REMOVED, Request
from specivo.conversations.models.source import Source
from specivo.conversations.policy import policy_for
from specivo.conversations.services import (
    erasure_blocks,
    erasure_subject,
    history_import_rows,
    passage_hooks,
    purge,
    request_tracking,
)
from specivo.conversations.services.conversation_service import lock_many
from specivo.conversations.services.erasure_subject import Subject
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in, values_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: Passages erased in one transaction.
BATCH = 200
_UNSYNCED = {"synchronize_session": False}


@dataclass(frozen=True, slots=True)
class Part:
    """One conversation of a running request, locked, with the person's speakers in it."""

    row: ErasureConversation
    conversation: Conversation
    subject: Subject
    speakers: tuple[Speaker, ...]


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------


async def find_accounts(session: AsyncSession, keys: Sequence[tuple[int, str]]) -> list[ChatIdentity | None]:
    """The accounts named by source and the source's id, in the order given; None for an unknown one."""
    return [await session.get(ChatIdentity, key, populate_existing=True) for key in keys]


async def open_request(
    session: AsyncSession, accounts: Collection[int], participants: Collection[int], *, keep_block: bool, actor: User
) -> ErasureRequest:
    row = ErasureRequest(
        subject={"accounts": sorted(accounts), "external_participants": sorted(participants)},
        status=PREVIEW,
        keep_block=keep_block,
        counts={},
        requested_by_id=actor.id,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return row


async def locked_request(session: AsyncSession, request_id: int) -> ErasureRequest | None:
    return await session.scalar(
        select(ErasureRequest)
        .where(ErasureRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def find_request(session: AsyncSession, request_id: int) -> ErasureRequest | None:
    return await session.get(ErasureRequest, request_id, populate_existing=True)


async def subject_of(session: AsyncSession, request: ErasureRequest) -> Subject:
    return await erasure_subject.load(session, request.subject)


async def confirm(
    session: AsyncSession, request: ErasureRequest, actor: User, listed: Collection[int] = ()
) -> list[Conversation]:
    """Start the erasure; returns the held conversations that keep it from starting, none when it started.

    The caller has locked the request and checked that it can be confirmed.
    *listed*: the conversations of meetings that name a picked participant
    as an attendee, whether they spoke there or not.
    """
    subject = await subject_of(session, request)
    await _lock_sources(session, subject)
    subject = await subject_of(session, request)
    if request.status == PREVIEW and len(subject.accounts) != len(request.subject["accounts"]):
        raise AppError(
            code="account_gone", message=_("An account is not stored any more. Ask for a new preview."), status_code=409
        )
    refuse_linked(subject)
    chats = await lock_many(session, {*await erasure_subject.speakers(session, subject), *listed})
    actor = await access.recheck_instance_admin(session, actor)
    held = [chat for chat in chats if chat.legal_hold]
    if held:
        return held
    await _block(session, request, subject)
    await _end_imports(session, subject, chats)
    await _add_parts(session, request, chats)
    left = await erasure_subject.connected(session, subject)
    request.counts = {
        "kept_speakers": left.kept_speakers,
        "connected_accounts": len(left.accounts),
        "connected_participants": len(left.participants),
    }
    request.status, request.error, request.attempts = RUNNING, None, 0
    request.confirmed_by_id, request.confirmed_at, request.finished_at = actor.id, datetime.now(UTC), None
    await session.flush()
    return []


def refuse_linked(subject: Subject) -> None:
    if any(account.user_id is not None for account in subject.accounts):
        raise AppError(
            code="account_linked_to_user",
            message=_("An account is linked to a user. Remove the link first; what users said is not erased here."),
            status_code=409,
        )


async def _lock_sources(session: AsyncSession, subject: Subject) -> None:
    """No batch of the accounts' sources runs until the transaction ends."""
    await session.execute(
        select(Source.id)
        .where(id_in(Source.id, {account.source_id for account in subject.accounts}))
        .order_by(Source.id)
        .with_for_update(key_share=True)
    )


async def _end_imports(session: AsyncSession, subject: Subject, chats: Sequence[Conversation]) -> None:
    """No file read before now is imported any more. The sources and *chats* are locked."""
    sources = {account.source_id for account in subject.accounts}
    await history_import_rows.cancel(session, sources, [chat.id for chat in chats])


async def finished_since(session: AsyncSession, moment: datetime) -> bool:
    """Whether an erasure ended after *moment*: what somebody read before may hold the person, unblocked by now.

    A minute more, for the clocks of two hosts and the time from ``finished_at`` to the commit.
    """
    since = moment - timedelta(minutes=1)
    return bool(await session.scalar(select(exists().where(ErasureRequest.finished_at >= since))))


async def _block(session: AsyncSession, request: ErasureRequest, subject: Subject) -> None:
    """What the end of the request needs is stored now: by then the accounts may be gone."""
    rows = [
        {
            "key_hash": erasure_blocks.account_key(account.source_id, account.external_user_id),
            "request_id": request.id,
            "kept": request.keep_block or account.do_not_record,
        }
        for account in subject.accounts
    ]
    if rows:
        stmt = insert(ErasureBlock).values(rows)
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="erasure_blocks_pkey", set_={"kept": ErasureBlock.kept | stmt.excluded.kept}
            )
        )


async def _add_parts(session: AsyncSession, request: ErasureRequest, chats: Sequence[Conversation]) -> None:
    if chats:
        # One finished before is opened again: a request that failed starts with everything there is now.
        stmt = insert(ErasureConversation).values(
            [{"request_id": request.id, "conversation_id": chat.id} for chat in chats]
        )
        await session.execute(
            stmt.on_conflict_do_update(
                constraint="erasure_conversations_pkey", set_={"finished_at": None, "withholds": True}
            )
        )


async def is_running(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a confirmed request still works on the conversation; asked under the conversation's lock."""
    found = await session.scalar(
        select(
            exists().where(
                ErasureConversation.conversation_id == conversation_id,
                ErasureRequest.id == ErasureConversation.request_id,
                ErasureRequest.status == RUNNING,
            )
        )
    )
    return bool(found)


async def refuse_while_running(session: AsyncSession, conversation: Conversation) -> None:
    """For a change that would take words of the person out of the job's sight, or keep them."""
    if await is_running(session, conversation.id):
        raise AppError(
            code="erasure_running",
            message=_("A person is being erased from this conversation. Try again when that is done."),
            status_code=409,
        )


# ---------------------------------------------------------------------------
# The job
# ---------------------------------------------------------------------------


async def running(session: AsyncSession) -> list[int]:
    """The confirmed requests that are not finished, oldest first; one whose steps fail waits for the others."""
    return list(
        await session.scalars(
            select(ErasureRequest.id)
            .where(ErasureRequest.status == RUNNING)
            .order_by(ErasureRequest.attempts, ErasureRequest.id)
        )
    )


async def next_part(session: AsyncSession, request_id: int) -> int | None:
    """The conversation the job takes next."""
    return await session.scalar(
        select(ErasureConversation.conversation_id)
        .where(ErasureConversation.request_id == request_id, ErasureConversation.finished_at.is_(None))
        .order_by(ErasureConversation.conversation_id)
        .limit(1)
    )


async def lock_part(session: AsyncSession, request: ErasureRequest, conversation_id: int) -> Part | None:
    """The conversation, its owner and its row of the request, locked; None when it was deleted meanwhile."""
    found = await session.get(Conversation, conversation_id, populate_existing=True)
    if found is None:
        return None
    await policy_for(found.kind).lock_owner(session, found)
    chats = await lock_many(session, [conversation_id])
    row = await session.get(ErasureConversation, (request.id, conversation_id), with_for_update=True)
    if not chats or row is None:
        return None
    subject = await subject_of(session, request)
    mine = await erasure_subject.speakers(session, subject, conversation_id)
    return Part(row, chats[0], subject, tuple(mine.get(conversation_id, ())))


async def replaced_history(session: AsyncSession, conversation: Conversation) -> int:
    """How many entries of the history of replaced transcripts will lose their text."""
    return await purge.count_replaced(session, conversation, ERASED_PLACEHOLDER)


async def next_numbers(session: AsyncSession, part: Part) -> list[int]:
    return await erasure_subject.numbers(session, part.conversation, part.speakers, BATCH)


async def words(session: AsyncSession, part: Part, numbers: Collection[int]) -> set[str]:
    """What passages *numbers* say and said, to find copies by; never shown and never stored."""
    return await purge.words_of(session, part.conversation, numbers)


async def purged_before(session: AsyncSession, part: Part, numbers: Collection[int]) -> set[int]:
    """Asked before :func:`erase`, which marks every redaction as purged."""
    return await purge.purged_before(session, part.conversation, numbers)


async def erase(session: AsyncSession, part: Part, numbers: Collection[int], actor: User) -> None:
    """Take the words of the person's passages *numbers* out of this schema."""
    chat = part.conversation
    changed = await purge.purge_passages(session, chat, numbers, ERASED_PLACEHOLDER, actor)
    if chat.kind == KIND_CHAT:
        await request_tracking.follow_deleted(session, chat, changed)
    note(part, {"passages": len(changed)})
    await session.flush()
    if set(await next_numbers(session, part)) == set(numbers):
        raise RuntimeError("the passages are still to be erased")  # counted as a failed try, never an endless run


def note(part: Part, counts: Mapping[str, int]) -> None:
    part.row.counts = {**part.row.counts, **{k: part.row.counts.get(k, 0) + n for k, n in counts.items() if n}}


async def close_part(session: AsyncSession, part: Part, actor: User) -> None:
    """Nothing the person said is left: take out who they were, and tell open pages."""
    chat = part.conversation
    names = {speaker.label for speaker in part.speakers} | part.subject.names
    await _note_merged(session, part)
    note(part, {"merged_in": await erasure_subject.merged_in(session, chat, part.speakers)})
    if part.speakers:
        await _forget_marks(session, part)
        await purge.forget_names(session, chat, names, ERASED_PERSON)
        await _forget_speakers(session, part)
    await _forget_replaced(session, part, actor)
    given = await erasure_subject.given_away(session, chat, part.speakers)
    part.row.given_away = sorted({*part.row.given_away, *given})
    _forget_direct_chat(part, names)
    unmapped = await erasure_subject.unmapped(session, [chat.id])
    note(part, {"unmapped_speakers": unmapped.get(chat.id, 0) - part.row.counts.get("unmapped_speakers", 0)})
    await passage_hooks.purged(session, chat.id)
    part.row.finished_at = datetime.now(UTC)
    await session.flush()
    policy = policy_for(chat.kind)
    await policy.announce(session, await policy.owner(session, chat), actor, ["transcript", "speakers"])


async def _forget_replaced(session: AsyncSession, part: Part, actor: User) -> None:
    """Also where the person only is an attendee: who spoke in a transcript that was replaced, nobody knows."""
    chat = part.conversation
    note(part, {"replaced_history": await purge.count_replaced(session, chat, ERASED_PLACEHOLDER)})
    labels = set(await session.scalars(select(Speaker.label).where(Speaker.conversation_id == chat.id)))
    await purge.forget_replaced(session, chat, labels, ERASED_PLACEHOLDER, actor.id)


async def _note_merged(session: AsyncSession, part: Part) -> None:
    """The passages of others that can hold the person's words since a merge, and those split from them later."""
    merged = await erasure_subject.merged_away(session, part.conversation, part.speakers)
    others = await erasure_subject.held_by_others(session, part.conversation, part.speakers, merged)
    part.row.merged_numbers = sorted({*part.row.merged_numbers, *others})


async def _forget_marks(session: AsyncSession, part: Part) -> None:
    """The person's reactions, and the reasons typed when their requests were dismissed."""
    chat, ids = part.conversation, [speaker.id for speaker in part.speakers]
    gone = await session.scalars(
        delete(PassageReaction)
        .where(
            PassageReaction.kind == chat.kind,
            PassageReaction.conversation_id == chat.id,
            id_in(PassageReaction.speaker_id, ids),
        )
        .returning(PassageReaction.passage_id)
        .execution_options(**_UNSYNCED)
    )
    note(part, {"reactions": len(gone.all())})
    await session.execute(
        update(Request)
        .where(
            Request.conversation_id == chat.id,
            id_in(Request.requester_speaker_id, ids),
            Request.dismiss_reason != MESSAGE_REMOVED,
        )
        .values(dismiss_reason=None)
        .execution_options(**_UNSYNCED)
    )


async def _forget_speakers(session: AsyncSession, part: Part) -> None:
    """The speakers stay, without a name, an account or a person."""
    chat_id = part.conversation.id
    taken = set(
        await session.scalars(
            select(Speaker.label).where(Speaker.conversation_id == chat_id, Speaker.label.startswith(ERASED_PERSON))
        )
    )
    for speaker in part.speakers:
        label, n = ERASED_PERSON, 1
        while label in taken:
            n += 1
            label = f"{ERASED_PERSON} {n}"
        taken.add(label)
        speaker.label, speaker.label_normalized = label, normalize_label(label)
        speaker.external_user_id = speaker.external_participant_id = None
        speaker.mapped_by = speaker.mapped_by_id = None
        speaker.mapped_via_api_key_id = speaker.mapped_on_behalf_of_id = None
        speaker.joined_at = speaker.left_at = speaker.period_started_at = speaker.retired_at = None
    note(part, {"speakers": len(part.speakers)})
    await session.flush()


def _forget_direct_chat(part: Part, names: set[str]) -> None:
    """A chat of two is named after the person, and often has their account's id as its own."""
    chat = part.conversation
    if chat.kind != KIND_CHAT:
        return
    title, sent = chat.title, chat.source_facts.get("title")
    theirs = any(
        (a.source_id, a.external_user_id) == (chat.source_id, chat.external_chat_id) for a in part.subject.accounts
    )
    if theirs or title in names:
        chat.title = ERASED_PERSON
    if theirs or sent in names:
        # The bot sends the name again with the next facts: from now on its title is not taken.
        chat.source_facts = {**chat.source_facts, "title": ERASED_PERSON, FACT_TITLE_ERASED: True}
    shown = [str(value).casefold() for value in (chat.title, chat.source_facts.get("title")) if value]
    if any(name.casefold() in value for name in names for value in shown):
        note(part, {"title_check": 1})
    if theirs:
        chat.external_chat_id, chat.cursors, chat.status = None, {}, STATUS_ARCHIVED


async def said(session: AsyncSession, part: Part) -> set[int]:
    """The numbers of everything the person said here."""
    return await erasure_subject.said(session, part.conversation, part.speakers)


async def deleted_before(session: AsyncSession, part: Part) -> set[int]:
    return await erasure_subject.deleted_before(session, part.conversation, part.speakers)


async def existing(session: AsyncSession, part: Part, numbers: Collection[int]) -> set[int]:
    """Those of *numbers* that are passages of the conversation (still)."""
    rows = await session.scalars(
        select(Passage.number).where(
            Passage.kind == part.conversation.kind,
            Passage.conversation_id == part.conversation.id,
            values_in(Passage.number, numbers),
        )
    )
    return set(rows)


async def is_untouched(session: AsyncSession, part: Part) -> bool:
    """Whether nothing was ever said, imported or erased in this conversation."""
    chat = part.conversation
    if chat.passage_sequence or any(part.row.counts.values()):
        return False
    known = [
        exists().where(model.kind == chat.kind, model.conversation_id == chat.id)
        for model in (Passage, PassageRevision)
    ]
    return not await session.scalar(select(or_(*known, exists().where(Speaker.conversation_id == chat.id))))


async def finish(session: AsyncSession, request: ErasureRequest, listed: Collection[int] = ()) -> list[Conversation]:
    """Remove the accounts; the conversations that keep the request from ending: held ones that came up meanwhile.

    A conversation where the person turned up since the confirmation is added,
    and the request goes on: ``request.status`` says which it was.
    """
    subject = await subject_of(session, request)
    await _lock_sources(session, subject)
    known = {conversation.id for _part, conversation in await parts_of(session, request.id)}
    chats = await lock_many(session, {*await erasure_subject.speakers(session, subject), *(set(listed) - known)})
    held = [chat for chat in chats if chat.legal_hold]
    if held:
        return held
    await _end_imports(session, subject, chats)
    if chats:
        await _add_parts(session, request, chats)
        return []
    # Counted again: a speaker may have been mapped to somebody else since the confirmation.
    kept = (await erasure_subject.connected(session, subject)).kept_speakers
    request.counts = {**request.counts, "kept_speakers": kept}
    await session.execute(
        delete(ErasureBlock)
        .where(ErasureBlock.request_id == request.id, ErasureBlock.kept.is_(False))
        .execution_options(**_UNSYNCED)
    )
    await session.execute(
        delete(IdentityMemory).where(erasure_subject.remembered(subject)).execution_options(**_UNSYNCED)
    )
    gone = [account.id for account in subject.accounts]
    await session.execute(delete(ChatIdentity).where(id_in(ChatIdentity.id, gone)).execution_options(**_UNSYNCED))
    request.status, request.error, request.finished_at = DONE, None, datetime.now(UTC)
    request.counts = await _totals(session, request)
    await session.flush()
    return []


async def _totals(session: AsyncSession, request: ErasureRequest) -> dict[str, int]:
    parts = await parts_of(session, request.id)
    totals: dict[str, int] = {**request.counts, "conversations": len(parts), "blocked_accounts": 0}
    for part, _conversation in parts:
        for name, value in part.counts.items():
            totals[name] = totals.get(name, 0) + value
    blocks = await session.scalars(select(ErasureBlock.key_hash).where(ErasureBlock.request_id == request.id))
    totals["blocked_accounts"] = len(blocks.all())
    return totals


async def fail(session: AsyncSession, request: ErasureRequest, error: str) -> None:
    """Give up until somebody confirms again; the accounts stay blocked, and what was erased stays erased."""
    request.status, request.error, request.finished_at = FAILED, error[:100], datetime.now(UTC)
    await session.flush()


async def parts_of(session: AsyncSession, request_id: int) -> list[tuple[ErasureConversation, Conversation]]:
    """The conversations of a request, for its report."""
    rows = await session.execute(
        select(ErasureConversation, Conversation)
        .join(Conversation, Conversation.id == ErasureConversation.conversation_id)
        .where(ErasureConversation.request_id == request_id)
        .order_by(Conversation.project_id, Conversation.kind, Conversation.number)
        .execution_options(populate_existing=True)
    )
    return list(rows.tuples().all())


async def sources(session: AsyncSession) -> list[int]:
    return list(await session.scalars(select(Source.id).order_by(Source.id)))


async def forget_unseen_accounts(session: AsyncSession, before: datetime, source_id: int) -> int:
    """Remove the source's accounts whose chats are all deleted: nobody is linked to them, and no chat names them.

    One that asked not to be recorded is kept, since the wish has to be found; so is one an open erasure is
    about, which looks for the person by it.
    """
    # As every change of accounts: a link or a preference being stored finds the row it just made.
    # A source that is busy just now is left for the next day.
    locked = select(Source.id).where(Source.id == source_id).with_for_update(key_share=True, skip_locked=True)
    if await session.scalar(locked) is None:
        return 0
    asked = exists().where(
        or_(
            ErasureRequest.status.in_((RUNNING, FAILED)),
            and_(ErasureRequest.status == PREVIEW, ErasureRequest.created_at > before),
        ),
        ErasureRequest.subject["accounts"].contains(func.to_jsonb(ChatIdentity.id)),
    )
    named = exists().where(
        Conversation.source_id == ChatIdentity.source_id,
        Speaker.conversation_id == Conversation.id,
        Speaker.external_user_id == ChatIdentity.external_user_id,
    )
    gone = await session.scalars(
        delete(ChatIdentity)
        .where(
            ChatIdentity.source_id == source_id,
            ChatIdentity.user_id.is_(None),
            ChatIdentity.do_not_record.is_(False),
            ChatIdentity.recorded_since.is_(None),  # an import must still know it
            ChatIdentity.last_seen_at < before,
            ~named,
            ~asked,
        )
        .returning(ChatIdentity.id)
        .execution_options(**_UNSYNCED)
    )
    return len(gone.all())
