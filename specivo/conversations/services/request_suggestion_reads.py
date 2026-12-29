"""What a model may read to suggest something about the requests of a chat, and what a request is about as a vector.

:func:`material` gives the latest messages people wrote, as they read now: a
hidden passage is its placeholder, a deleted message is left out, and nobody
is named; what only an export file says is left out, as anybody can have
written it; and the messages a suggestion could be about. With none of those
there is nothing to ask a model.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import String, and_, cast, false, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.request import OPEN, Request
from specivo.conversations.models.request_suggestion import KIND_NO_REPLY, KIND_REQUEST
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from specivo.conversations.services import request_tracking
from specivo.conversations.services.chat_excerpts import messages_by_number
from specivo.conversations.services.file_messages import in_chunk, only_in_file
from specivo.conversations.services.request_bursts import covers
from specivo.conversations.services.request_suggestions import (
    CITED_MAX,
    OPEN_MAX,
    READ_MAX,
    standing,
    suggested_numbers,
)


@dataclass(frozen=True, slots=True)
class Line:
    """A message as a model reads it."""

    number: int
    side: Literal["client", "staff"]
    text: str


@dataclass(frozen=True, slots=True)
class Material:
    """*lines* by time; *about*: the messages a suggestion of *kind* may name, a whole request at a time."""

    kind: str
    lines: list[Line]
    about: list[list[int]]


async def material(session: AsyncSession, chat: Conversation, limit: int) -> Material:
    """The last *limit* messages of the chat; the kind follows the project's rule (``RequestRules``).

    Where every client message is a request, the question is which of them need no reply; elsewhere, which
    messages are requests.
    """
    rules = await request_tracking.rules_of(session, chat.project_id)
    kind = KIND_NO_REPLY if rules.every_client_message else KIND_REQUEST
    latest = (
        select(Passage.number)
        .where(
            Passage.kind == chat.kind,
            Passage.conversation_id == chat.id,
            *request_tracking.still_said(),
            ~only_in_file(),
        )
        .order_by(Passage.occurred_at.desc(), Passage.number.desc())
        .limit(limit)
    )
    numbers = list(await session.scalars(latest))
    clients, staff = await request_tracking.said(session, chat, Passage.number.in_(numbers))
    by_client = {m.number for m in clients}
    people = by_client | {m.number for m in staff}
    lines = [
        Line(m.number, "client" if m.number in by_client else "staff", m.text)
        for m in await messages_by_number(session, chat, sorted(people))
        if m.text.strip()
    ]
    requests = await request_tracking.covering(session, chat, clients)
    if kind == KIND_REQUEST:
        groups = [[m.number] for m in clients if not any(covers(r, m) for r in requests)]
    else:
        waiting = [r for r in requests if r.status == OPEN]
        theirs = await request_tracking.messages_by_request(session, chat, waiting, most=READ_MAX)
        groups = [[m.number for m in theirs[r.id]] for r in waiting]
    if len(await standing(session, chat)) >= OPEN_MAX:
        return Material(kind, lines, [])  # nothing more would be stored
    taken = await suggested_numbers(session, chat, kind, {n for group in groups for n in group})
    shown = {line.number for line in lines} & by_client
    about = [g for g in groups if g and len(g) <= CITED_MAX and shown.issuperset(g) and taken.isdisjoint(g)]
    return Material(kind, lines, about)


async def request_vector(
    session: AsyncSession, chat: Conversation, request: Request, model_id: int
) -> tuple[str | None, bool]:
    """The mean vector (a pgvector literal) of the search chunks with the request's messages; None while none has one.

    And whether one of the chunks has words that only an export file says. Only stored vectors are read: no
    model runs.
    """
    numbers = [m.number for m in await request_tracking.messages_of(session, chat, request)]
    ids = await session.scalars(
        select(Passage.id).where(
            Passage.kind == chat.kind, Passage.conversation_id == chat.id, Passage.number.in_(numbers)
        )
    )
    found = await session.execute(
        select(cast(func.avg(PassageEmbedding.embedding), String), func.coalesce(func.bool_or(in_chunk()), false()))
        .select_from(PassageChunk)
        .join(
            PassageEmbedding,
            and_(PassageEmbedding.kind == PassageChunk.kind, PassageEmbedding.chunk_id == PassageChunk.id),
        )
        .where(
            PassageChunk.kind == chat.kind,
            PassageChunk.conversation_id == chat.id,
            PassageChunk.occurred_to >= request.opened_at,
            PassageChunk.occurred_from <= request.last_at,
            PassageChunk.passage_ids.overlap(list(ids)),
            PassageEmbedding.model_id == model_id,
        )
    )
    vector, imported = found.one()
    return vector, imported
