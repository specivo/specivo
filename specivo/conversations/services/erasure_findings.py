"""What an erasure would touch in each conversation: for its preview, and again when somebody confirms it.

:func:`look` answers both, so the confirmation compares what the preview was
made of. Of every number the preview shows, :attr:`Finding.facts` says which
passages or rows it counts: as many others are another finding.

Someone who goes on writing would make every confirmation come too late. So
messages of the picked person that came to a chat after the preview are not
part of the facts, which is what *seen* is for: the last message number the
preview saw of each chat. The job erases them anyway. Later messages that
were somebody else's before are part of them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, Text, cast, exists, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import KIND_CHAT, Conversation
from specivo.conversations.models.passage import ERASED_PLACEHOLDER, Passage, PassageRevision, Speaker
from specivo.conversations.services import erasure_subject, purge
from specivo.conversations.services.conversation_service import by_ids
from specivo.conversations.services.erasure_subject import Subject
from specivo.core.sql_ids import id_in


@dataclass(frozen=True, slots=True)
class Finding:
    """One conversation: the numbers the preview shows, and what they count."""

    conversation: Conversation
    passages: int
    merged_in: int
    given_away: int
    unmapped_speakers: int
    replaced_history: int
    #: The last message of a chat the facts know of; None when they cover every passage.
    seen: int | None
    #: What the numbers count, as plain values.
    facts: list[Any]


async def look(
    session: AsyncSession, subject: Subject, listed: Collection[int], seen: Mapping[int, int] | None = None
) -> list[Finding]:
    """Every conversation with words of the person, and *listed*, in order of project, kind and number.

    *seen*: what an earlier look saw of each chat (:attr:`Finding.seen`), to compare with it; without it
    everything there is now is seen.
    """
    speakers = await erasure_subject.speakers(session, subject)
    chats = await by_ids(session, sorted({*speakers, *listed}))
    unmapped = await erasure_subject.unmapped(session, list(chats))
    ordered = sorted(chats.values(), key=lambda c: (c.project_id, c.kind, c.number))
    return [
        await _look_at(session, chat, speakers.get(chat.id, []), unmapped.get(chat.id, []), seen) for chat in ordered
    ]


async def _look_at(
    session: AsyncSession,
    chat: Conversation,
    mine: Collection[Speaker],
    unmapped: Collection[int],
    seen: Mapping[int, int] | None,
) -> Finding:
    until = await _last_number(session, chat) if seen is None else seen.get(chat.id)
    if chat.kind != KIND_CHAT:
        until = None
    passages, theirs = await _passages(session, chat, mine, until)
    merged = await erasure_subject.merged_in(session, chat, mine)
    given = await erasure_subject.given_away(session, chat, mine)
    replaced, history = await purge.replaced(session, chat, ERASED_PLACEHOLDER)
    return Finding(
        conversation=chat,
        passages=passages,
        merged_in=len(merged),
        given_away=len(given),
        unmapped_speakers=len(unmapped),
        replaced_history=replaced,
        seen=until,
        facts=[
            chat.id,
            sorted(speaker.id for speaker in mine),
            theirs,
            sorted(merged),
            sorted(given),
            sorted(unmapped),
            history,
        ],
    )


async def _last_number(session: AsyncSession, chat: Conversation) -> int:
    stmt = select(func.max(Passage.number)).where(Passage.kind == chat.kind, Passage.conversation_id == chat.id)
    return int(await session.scalar(stmt) or 0)


async def _passages(
    session: AsyncSession, chat: Conversation, mine: Collection[Speaker], until: int | None
) -> tuple[int, str]:
    """How many passages of the person have words, and a digest of which, up to number *until* when given."""
    known: ColumnElement[bool] = true()
    if until is not None:
        known = or_(Passage.number <= until, _was_somebody_elses(chat, mine))
    which = func.string_agg(
        cast(Passage.number, Text) + literal(":") + cast(Passage.speaker_id, Text),
        aggregate_order_by(literal(","), Passage.number),
    )
    stmt = select(func.count(), func.md5(func.coalesce(which.filter(known), ""))).where(
        *erasure_subject.with_words(chat, mine)
    )
    total, digest = (await session.execute(stmt)).one()
    return int(total), str(digest)


def _was_somebody_elses(chat: Conversation, mine: Collection[Speaker]) -> ColumnElement[bool]:
    row = PassageRevision
    return exists().where(
        row.kind == chat.kind,
        row.conversation_id == chat.id,
        row.passage_number == Passage.number,
        row.action == "change_speaker",
        or_(row.old_speaker_id.is_(None), ~id_in(row.old_speaker_id, [speaker.id for speaker in mine])),
    )
