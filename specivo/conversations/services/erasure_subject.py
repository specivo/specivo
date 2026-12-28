"""Whose data a request erases: accounts of chat sources and external participants, and where they spoke.

An administrator picks both by hand: nothing here decides that two accounts
are one person. What is connected to the picked ones and was not picked
(:func:`connected`) is shown before the confirmation.

A picked account's speakers are erased in every chat of its source, former
ones too, except those that are somebody else: a speaker mapped to a user, or
to an external participant who was not picked, wrote what it wrote as that
person (an account can change hands). A picked participant's speakers are
erased in every chat and meeting. An account linked to a user is refused:
users are members, and what they said is not erased by this.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_MEETING, Conversation, MessageKey
from specivo.conversations.models.identity import ChatIdentity, IdentityMemory
from specivo.conversations.models.message import PassageAttachment
from specivo.conversations.models.passage import (
    ERASED_PERSON,
    ERASED_PLACEHOLDER,
    STATE_DELETED,
    Passage,
    PassageRevision,
    Speaker,
)
from specivo.conversations.services import purge, transcript_redaction
from specivo.core.sql_ids import id_in, values_in


@dataclass(frozen=True, slots=True)
class Subject:
    """The picked accounts that are still stored, and the ids of the picked external participants."""

    accounts: tuple[ChatIdentity, ...]
    participants: frozenset[int]

    @property
    def names(self) -> set[str]:
        """What the accounts call themselves."""
        return {name for a in self.accounts for name in (a.display_name, a.username) if name}


@dataclass(frozen=True, slots=True)
class Connected:
    """What belongs with the picked accounts and participants and was not picked."""

    accounts: tuple[ChatIdentity, ...]
    participants: frozenset[int]
    #: Speakers of the picked accounts that stay: they are mapped to a user or to somebody not picked.
    kept_speakers: int


async def load(session: AsyncSession, stored: dict[str, list[int]]) -> Subject:
    """The subject as a request stores it: ids only."""
    accounts = await session.scalars(
        select(ChatIdentity)
        .where(id_in(ChatIdentity.id, stored["accounts"]))
        .order_by(ChatIdentity.id)
        .execution_options(populate_existing=True)
    )
    return Subject(tuple(accounts), frozenset(stored["external_participants"]))


def _by_account(accounts: Iterable[ChatIdentity]) -> ColumnElement[bool]:
    """Speakers (joined to their conversation) of any of *accounts*."""
    by_source: dict[int, list[str]] = defaultdict(list)
    for account in accounts:
        by_source[account.source_id].append(account.external_user_id)
    return or_(
        *(
            and_(Conversation.source_id == source_id, values_in(Speaker.external_user_id, ids))
            for source_id, ids in by_source.items()
        ),
        false(),
    )


async def speakers(
    session: AsyncSession, subject: Subject, conversation_id: int | None = None
) -> dict[int, list[Speaker]]:
    """The person's speakers by conversation; of *conversation_id* only when given."""
    as_nobody_else = and_(
        Speaker.user_id.is_(None),
        or_(Speaker.external_participant_id.is_(None), id_in(Speaker.external_participant_id, subject.participants)),
    )
    stmt = (
        select(Speaker)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(
            or_(
                and_(_by_account(subject.accounts), as_nobody_else),
                id_in(Speaker.external_participant_id, subject.participants),
            )
        )
        .order_by(Speaker.conversation_id, Speaker.id)
        .execution_options(populate_existing=True)
    )
    if conversation_id is not None:
        stmt = stmt.where(Speaker.conversation_id == conversation_id)
    found: dict[int, list[Speaker]] = defaultdict(list)
    for speaker in await session.scalars(stmt):
        found[speaker.conversation_id].append(speaker)
    return dict(found)


async def connected(session: AsyncSession, subject: Subject) -> Connected:
    """See the module docstring."""
    rows = await session.execute(
        select(Speaker.user_id, Speaker.external_participant_id)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(_by_account(subject.accounts))
    )
    mapped = rows.tuples().all()
    people = {participant for _user, participant in mapped if participant is not None}
    kept = sum(user is not None or (p is not None and p not in subject.participants) for user, p in mapped)
    memory = IdentityMemory
    remembered = await session.scalars(select(memory.external_participant_id).where(_remembered_as(subject.accounts)))
    people |= set(remembered)
    keys = {(a.source_id, a.external_user_id) for a in subject.accounts}
    others = await session.execute(
        select(Conversation.source_id, Speaker.external_user_id)
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(id_in(Speaker.external_participant_id, subject.participants), Speaker.external_user_id.is_not(None))
        .union(
            select(memory.source_id, memory.external_user_id).where(
                id_in(memory.external_participant_id, subject.participants)
            )
        )
    )
    missing = {(s, account) for s, account in others.tuples() if s is not None and account is not None} - keys
    accounts = await _accounts(session, missing)
    return Connected(tuple(accounts), frozenset(people - subject.participants), kept)


def _remembered_as(accounts: Iterable[ChatIdentity]) -> ColumnElement[bool]:
    return or_(
        *(
            and_(IdentityMemory.source_id == a.source_id, IdentityMemory.external_user_id == a.external_user_id)
            for a in accounts
        ),
        false(),
    )


def remembered(subject: Subject) -> ColumnElement[bool]:
    """The rows of what projects remember of the person."""
    return or_(_remembered_as(subject.accounts), id_in(IdentityMemory.external_participant_id, subject.participants))


async def _accounts(session: AsyncSession, keys: Collection[tuple[int, str]]) -> list[ChatIdentity]:
    by_source: dict[int, list[str]] = defaultdict(list)
    for source_id, account in keys:
        by_source[source_id].append(account)
    found: list[ChatIdentity] = []
    for source_id, ids in sorted(by_source.items()):
        found += await session.scalars(
            select(ChatIdentity)
            .where(ChatIdentity.source_id == source_id, values_in(ChatIdentity.external_user_id, ids))
            .order_by(ChatIdentity.id)
        )
    return found


# ---------------------------------------------------------------------------
# What they said
# ---------------------------------------------------------------------------


def _with_words(conversation: Conversation, mine: Collection[Speaker]) -> tuple[ColumnElement[bool], ...]:
    return (
        Passage.kind == conversation.kind,
        Passage.conversation_id == conversation.id,
        id_in(Passage.speaker_id, [speaker.id for speaker in mine]),
        Passage.state != STATE_DELETED,
        or_(Passage.text != ERASED_PLACEHOLDER, *_more_than_text(conversation)),
    )


def _more_than_text(conversation: Conversation) -> list[ColumnElement[bool]]:
    """What a passage has until it is erased. Its text proves nothing: anybody can write ``[erased]``."""
    file, row, key = PassageAttachment, PassageRevision, MessageKey
    here = conversation.kind, conversation.id
    return [
        exists().where(file.kind == here[0], file.passage_id == Passage.id),
        purge.has_hidden(conversation),
        exists().where(
            row.kind == here[0],
            row.conversation_id == here[1],
            row.passage_number == Passage.number,
            purge.has_text(ERASED_PLACEHOLDER),
        ),
        exists().where(
            key.conversation_id == here[1], key.external_id == Passage.external_id, key.state != STATE_DELETED
        ),
    ]


async def count(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> int:
    """How many passages of the person still have words."""
    total = await session.scalar(select(func.count()).select_from(Passage).where(*_with_words(conversation, mine)))
    return int(total or 0)


async def numbers(
    session: AsyncSession, conversation: Conversation, mine: Collection[Speaker], limit: int
) -> list[int]:
    """At most *limit* numbers of the person's passages that still have words, live ones first.

    The later ones have no passage any more: it was deleted, or merged into
    another, and only the history still says what it said.
    """
    live = await session.scalars(
        select(Passage.number).where(*_with_words(conversation, mine)).order_by(Passage.number).limit(limit)
    )
    found = list(live)
    return found or sorted(await _only_in_history(session, conversation, mine))[:limit]


async def _only_in_history(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> set[int]:
    row = PassageRevision
    merged = await _merges(session, conversation, mine, row.details["merged_text"].astext != ERASED_PLACEHOLDER)
    deleted = await session.scalars(
        select(row.passage_number).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "delete",
            row.old_text != ERASED_PLACEHOLDER,
            id_in(row.old_speaker_id, [speaker.id for speaker in mine]),
        )
    )
    return merged | {number for number in deleted if number is not None}


async def said(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> set[int]:
    """The numbers of everything the person said that is still known, erased and deleted passages too."""
    ids = [speaker.id for speaker in mine]
    live = await session.scalars(
        select(Passage.number).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            id_in(Passage.speaker_id, ids),
        )
    )
    row = PassageRevision
    deleted = await session.scalars(
        select(row.passage_number).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "delete",
            id_in(row.old_speaker_id, ids),
        )
    )
    found = {*live, *deleted, *await merged_away(session, conversation, mine)}
    return {number for number in found if number is not None}


async def deleted_before(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> set[int]:
    """The numbers of the person's messages that were deleted before: nobody knows any more what they said."""
    found = await session.scalars(
        select(Passage.number).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            id_in(Passage.speaker_id, [speaker.id for speaker in mine]),
            Passage.state == STATE_DELETED,
        )
    )
    return set(found)


async def merged_in(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> int:
    """How many passages of somebody else were merged into the person's: their words are erased with it."""
    if conversation.kind != KIND_MEETING or not mine:
        return 0
    row = PassageRevision
    labels = await session.scalars(
        select(row.details["merged_speaker"].astext).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "merge",
            row.details["forced"].as_boolean(),
            values_in(row.passage_number, await said(session, conversation, mine)),
        )
    )
    return sum(label not in {speaker.label for speaker in mine} for label in labels)


async def unmapped(session: AsyncSession, conversation_ids: Collection[int]) -> dict[int, int]:
    """How many speakers of each meeting nobody mapped: one of them may be the person."""
    rows = await session.execute(
        select(Speaker.conversation_id, func.count())
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(
            id_in(Speaker.conversation_id, conversation_ids),
            Conversation.kind == KIND_MEETING,
            Speaker.user_id.is_(None),
            Speaker.external_participant_id.is_(None),
            Speaker.label.not_like(f"{ERASED_PERSON}%"),
        )
        .group_by(Speaker.conversation_id)
    )
    return dict(rows.tuples().all())


async def merged_away(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> set[int]:
    """The numbers the person's passages had before they were merged into another."""
    return await _merges(session, conversation, mine)


async def given_away(session: AsyncSession, conversation: Conversation, mine: Collection[Speaker]) -> set[int]:
    """The passages that were the person's until an edit gave them to another speaker, who has their words now."""
    row = PassageRevision
    moved = await session.scalars(
        select(row.passage_number).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "change_speaker",
            id_in(row.old_speaker_id, [speaker.id for speaker in mine]),
        )
    )
    return await held_by_others(session, conversation, mine, {number for number in moved if number is not None})


async def held_by_others(
    session: AsyncSession, conversation: Conversation, mine: Collection[Speaker], numbers: Collection[int]
) -> set[int]:
    """Whatever shares words with passages *numbers* and is not the person's: stored, or deleted and in the history."""
    if not numbers:
        return set()
    lineage = await transcript_redaction.lineage_of(session, conversation, numbers)
    ids = [speaker.id for speaker in mine]
    live = await session.scalars(
        select(Passage.number).where(
            Passage.kind == conversation.kind,
            Passage.conversation_id == conversation.id,
            values_in(Passage.number, lineage),
            func.coalesce(Passage.speaker_id, 0).not_in(ids),
            Passage.text != ERASED_PLACEHOLDER,
        )
    )
    row = PassageRevision
    deleted = await session.scalars(
        select(row.passage_number).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "delete",
            values_in(row.passage_number, lineage),
            func.coalesce(row.old_speaker_id, 0).not_in(ids),
            row.old_text != ERASED_PLACEHOLDER,
        )
    )
    return {number for number in (*live, *deleted) if number is not None}


async def _merges(
    session: AsyncSession, conversation: Conversation, mine: Collection[Speaker], *where: ColumnElement[bool]
) -> set[int]:
    """A merge names the second passage's speaker by label only; a transcript has one speaker of a label."""
    row = PassageRevision
    found = await session.scalars(
        select(row.details["merged_number"].as_integer()).where(
            row.kind == conversation.kind,
            row.conversation_id == conversation.id,
            row.action == "merge",
            values_in(row.details["merged_speaker"].astext, [speaker.label for speaker in mine]),
            *where,
        )
    )
    return {number for number in found if number is not None}
