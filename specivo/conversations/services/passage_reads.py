"""Passages as core reads them: by number, by id, the text of a range, and part of a statement over people.

Core keeps passage links (``passage_links``) and meetings; it never names a
``conv`` table itself. It asks here, by conversation or passage ids it
already holds, and gets plain values back (:class:`PassageRef`).
:func:`speakers_naming` builds part of a core statement instead: an allowed
cross-schema join (:mod:`specivo.conversations.cross_schema_allowlist`) that
tags its SQL. Excerpts have their own reads (``excerpts``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, exists, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from specivo.conversations.cross_schema_allowlist import comment
from specivo.conversations.models.conversation import KIND_MEETING, Conversation
from specivo.conversations.models.passage import STATE_LIVE, Passage, Speaker
from specivo.conversations.policy import policy_for
from specivo.core.sql_ids import id_in


@dataclass(frozen=True, slots=True)
class PassageRef:
    """One passage as core reads it."""

    id: uuid.UUID
    conversation_id: int
    project_id: int
    kind: str
    number: int
    position: int | None
    start_ms: int | None
    speaker_id: int | None
    text: str


_COLUMNS = (
    Passage.id,
    Passage.conversation_id,
    Passage.project_id,
    Passage.kind,
    Passage.number,
    Passage.position,
    Passage.start_ms,
    Passage.speaker_id,
    Passage.text,
)


def reading_order(kind: str) -> tuple[InstrumentedAttribute[Any], ...]:
    """The columns that put the passages of a conversation of *kind* in reading order: its policy says by what."""
    first = Passage.occurred_at if policy_for(kind).reads_by_time else Passage.position
    return first, Passage.number


def escape_like(value: str) -> str:
    """*value* as plain text inside a ``LIKE`` pattern with ``escape="\\"``."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def words_like(column: Any, words: str) -> ColumnElement[bool]:
    """Whether *column* holds *words*, any case, also where the text has a line break and *words* a space."""
    pattern = f"%{escape_like(' '.join(words.split()))}%"
    return func.regexp_replace(column, r"\s+", " ", "g").ilike(pattern, escape="\\")


def _ref(row: Any) -> PassageRef:
    return PassageRef(*row)


async def passage_by_number(session: AsyncSession, conversation_id: int, kind: str, number: int) -> PassageRef | None:
    """Passage *number* of the conversation, read afresh; None when it has none."""
    row = (
        await session.execute(
            select(*_COLUMNS).where(
                Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.number == number
            )
        )
    ).first()
    return _ref(row) if row is not None else None


async def passages_by_numbers(
    session: AsyncSession, conversation_id: int, kind: str, numbers: Iterable[int]
) -> dict[int, PassageRef]:
    """The live passages of the conversation among *numbers*, by number; one query, missing numbers left out."""
    wanted = sorted({int(n) for n in numbers})
    if not wanted:
        return {}
    rows = await session.execute(
        select(*_COLUMNS).where(
            Passage.kind == kind,
            Passage.conversation_id == conversation_id,
            Passage.state == STATE_LIVE,
            Passage.number.in_(wanted),
        )
    )
    return {ref.number: ref for ref in map(_ref, rows.all())}


async def passage_times_by_number(
    session: AsyncSession, kind: str, wanted: Iterable[tuple[int, int]]
) -> dict[tuple[int, int], datetime]:
    """When each passage of *wanted* (``(conversation id, passage number)``) last changed, if it exists.

    One query for any number of passages; no text is read. A number with no
    passage (never given, or deleted) is left out.
    """
    pairs = sorted(set(wanted))
    if not pairs:
        return {}
    rows = await session.execute(
        select(Passage.conversation_id, Passage.number, Passage.updated_at).where(
            Passage.kind == kind,
            Passage.state == STATE_LIVE,
            tuple_(Passage.conversation_id, Passage.number).in_(pairs),
        )
    )
    return {(int(cid), int(number)): updated for cid, number, updated in rows.all()}


async def passages_by_ids(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, PassageRef]:
    """The passages of *ids* that exist, by id (any conversation, any kind)."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(*_COLUMNS).where(Passage.id.in_(wanted)))
    return {ref.id: ref for ref in map(_ref, rows.all())}


async def passage_homes(session: AsyncSession, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The conversation of each of *ids* that exists, by passage id; no text is read (sweeps, checks)."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(select(Passage.id, Passage.conversation_id).where(Passage.id.in_(wanted)))
    return {pid: int(cid) for pid, cid in rows.all()}


async def texts_between(
    session: AsyncSession, conversation_id: int, kind: str, first_position: int | None, last_position: int | None
) -> list[str]:
    """The texts of the conversation's passages from *first_position* to *last_position*, in reading order."""
    rows = await session.execute(
        select(Passage.text)
        .where(
            Passage.kind == kind,
            Passage.conversation_id == conversation_id,
            Passage.position.between(first_position, last_position),
        )
        .order_by(Passage.position)
    )
    return list(rows.scalars())


async def scan_texts(
    session: AsyncSession,
    conversation_id: int,
    kind: str,
    *,
    after: uuid.UUID,
    limit: int,
    ids: Sequence[uuid.UUID] | None = None,
) -> list[tuple[uuid.UUID, int, str]]:
    """``(id, number, text)`` of up to *limit* passages with an id after *after*, by id (of *ids* only, when given)."""
    stmt = select(Passage.id, Passage.number, Passage.text).where(
        Passage.kind == kind, Passage.conversation_id == conversation_id, Passage.id > after
    )
    if ids is not None:
        stmt = stmt.where(Passage.id.in_(sorted(set(ids))))
    return [(pid, number, text) for pid, number, text in await session.execute(stmt.order_by(Passage.id).limit(limit))]


async def last_passage_ms(session: AsyncSession, kind: str, conversation_ids: Iterable[int]) -> dict[int, int]:
    """The latest passage time (end, else start) of each conversation, by conversation id; one query."""
    ids = sorted(set(conversation_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Passage.conversation_id, func.max(func.coalesce(Passage.end_ms, Passage.start_ms)))
        .where(Passage.kind == kind, Passage.conversation_id.in_(ids))
        .group_by(Passage.conversation_id)
    )
    return {cid: int(end) for cid, end in rows.all() if end is not None}


async def mapped_external_ids(session: AsyncSession, conversation_id: int) -> set[int]:
    """The external participants the conversation's speakers are mapped to."""
    rows = await session.scalars(
        select(Speaker.external_participant_id).where(
            Speaker.conversation_id == conversation_id, Speaker.external_participant_id.is_not(None)
        )
    )
    return {eid for eid in rows if eid is not None}


async def user_speaker_counts(
    session: AsyncSession, kind: str, conversation_ids: Iterable[int]
) -> list[tuple[int, int, int]]:
    """``(conversation id, user id, live passages spoken)`` of the speakers mapped to a user; one query.

    Only speakers mapped to a user (``speakers.user_id``) and only live
    passages count; a speaker without a passage left is not listed.
    """
    ids = sorted(set(conversation_ids))
    if not ids:
        return []
    rows = await session.execute(
        select(Speaker.conversation_id, Speaker.user_id, func.count(Passage.id))
        .join(
            Passage,
            (Passage.speaker_id == Speaker.id) & (Passage.conversation_id == Speaker.conversation_id),
        )
        .where(
            Passage.kind == kind,
            Passage.state == STATE_LIVE,
            id_in(Speaker.conversation_id, ids),
            Speaker.user_id.is_not(None),
        )
        .group_by(Speaker.conversation_id, Speaker.user_id)
        .order_by(Speaker.conversation_id, Speaker.user_id)
    )
    return [(int(cid), int(uid), int(n)) for cid, uid, n in rows.all() if uid is not None]


async def conversations_spoken_in(session: AsyncSession, kind: str, user_ids: Iterable[int]) -> dict[int, set[int]]:
    """The conversations of *kind* in which each of *user_ids* speaks at least one live passage; one query."""
    ids = sorted(set(user_ids))
    if not ids:
        return {}
    rows = await session.execute(
        select(Speaker.user_id, Speaker.conversation_id)
        .where(
            id_in(Speaker.user_id, ids),
            exists(
                select(Passage.id).where(
                    Passage.kind == kind,
                    Passage.state == STATE_LIVE,
                    Passage.speaker_id == Speaker.id,
                    Passage.conversation_id == Speaker.conversation_id,
                )
            ),
        )
        .distinct()
    )
    out: dict[int, set[int]] = {}
    for user_id, conversation_id in rows.all():
        if user_id is not None:
            out.setdefault(int(user_id), set()).add(int(conversation_id))
    return out


def chat_speakers_naming(
    external_participant_id: Any, conversations: ColumnElement[bool] | None = None
) -> ColumnElement[bool]:
    """True where a speaker of a chat or mail conversation is mapped to that person.

    With *conversations*, only of those it matches (``access.visible_conversations_clause``).
    The allowed join ``external_participant_use``.
    """
    stmt = (
        select(Speaker.id)
        .prefix_with(comment("external_participant_use"))
        .join(Conversation, Conversation.id == Speaker.conversation_id)
        .where(Speaker.external_participant_id == external_participant_id, Conversation.kind != KIND_MEETING)
    )
    return exists(stmt if conversations is None else stmt.where(conversations))


def speakers_naming(external_participant_id: Any, conversation_ids: Select[Any]) -> ColumnElement[bool]:
    """True where a speaker of one of *conversation_ids* (a core select of ids) is mapped to that person.

    The allowed join ``external_participant_use``.
    """
    return exists(
        select(Speaker.id)
        .prefix_with(comment("external_participant_use"))
        .where(
            Speaker.external_participant_id == external_participant_id,
            Speaker.conversation_id.in_(conversation_ids),
        )
    )
