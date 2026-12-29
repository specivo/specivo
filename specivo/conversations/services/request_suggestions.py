"""Suggestions about requests: checked and stored for a person to decide (``models/request_suggestion``).

They come from an agent or from the project's own model, so each one is
checked on its own against the chat as it is now, under its lock; one that
fails is left out, with a reason, and the others go on.

- The messages it names are clients', still there, and of one thread. One that
  only an export file has is not found, also when a person marked it.
- Its ``quote`` is a literal excerpt of one of them, white space and control
  characters aside. It proves that the proposer read what it names, and is not
  kept.
- ``request``: none of them is in a request, and they follow each other: a
  request is a stretch of its thread, so it would take in what is between.
- ``no_reply_needed``: they are **all** the messages of one open request, so
  nobody dismisses one with a message the proposer has not judged.
- Nothing is proposed twice: not about a message a suggestion of the same kind
  is or was about, also when that was rejected.

The same rules decide whether a suggestion still stands: one the chat has
moved past is not listed, cannot be accepted (409 ``suggestion_stale``), and
goes with the next proposals. An open one goes at once when a message it names
is edited, redacted or deleted (:func:`_messages_changed`).

Who may decide is core's rule (``specivo.services.request_suggestions``):
:func:`begin_decision` locks the chat, core checks, :func:`accept` or
:func:`reject` finishes. Accepting does what a person does by hand
(``services/requests``), with the proposer as the request's origin.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.request import OPEN, Request
from specivo.conversations.models.request_suggestion import (
    ACCEPTED,
    KIND_REQUEST,
    PROPOSED,
    REJECTED,
    RequestSuggestion,
)
from specivo.conversations.policy import EVENT_REQUEST_SUGGESTION_DECIDED
from specivo.conversations.services import request_tracking, requests
from specivo.conversations.services.chat_excerpts import messages_by_number
from specivo.conversations.services.file_messages import only_in_file
from specivo.conversations.services.ingest_hooks import IngestedMessage, register_after_change
from specivo.conversations.services.request_bursts import Message
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.untrusted_text import normalise_space, strip_controls

if TYPE_CHECKING:
    from specivo.models.user import User

#: How many suggestions of a chat wait for a decision at most.
OPEN_MAX = 50
#: How many messages one suggestion names at most.
CITED_MAX = 20
#: How many messages of a request are read to compare them with those named: a request can grow without end.
READ_MAX = 100

CODE_ALREADY_DECIDED = "already_decided"
CODE_STALE = "suggestion_stale"

# Why an item is left out (stable codes).
DROP_NOT_FOUND = "message_not_found"
DROP_NOT_A_CLIENT = "not_a_client_message"
DROP_THREADS = "several_threads"
DROP_QUOTE = "quote_not_in_messages"
DROP_BETWEEN = "messages_in_between"
DROP_IN_REQUEST = "already_a_request"
DROP_NO_REQUEST = "no_open_request"
DROP_REQUEST_HAS_MORE = "request_has_more_messages"
DROP_ALREADY_SUGGESTED = "already_suggested"
DROP_TOO_MANY = "too_many_open_suggestions"


@dataclass(frozen=True, slots=True)
class Proposed:
    """One item of a proposer: its kind, the numbers of the messages, and words of one of them."""

    kind: str
    numbers: tuple[int, ...]
    quote: str


@dataclass(slots=True)
class _Facts:
    """The chat as it is now, as far as some suggestions name it."""

    clients: dict[int, Message] = field(default_factory=dict)
    staff: set[int] = field(default_factory=set)
    requests: list[Request] = field(default_factory=list)
    messages: dict[int, list[Message]] = field(default_factory=dict)
    #: The named messages that others were written between.
    interrupted: set[tuple[int, ...]] = field(default_factory=set)

    def named(self, numbers: Collection[int]) -> list[Message]:
        """The clients' messages among *numbers*, by time."""
        return sorted((self.clients[n] for n in numbers if n in self.clients), key=lambda m: m.place)

    def around(self, messages: Sequence[Message]) -> list[Request]:
        """The requests that share time with *messages* (by time, of one thread) in their thread."""
        first, last = messages[0], messages[-1]
        return [
            r
            for r in self.requests
            if r.thread_id == first.thread_id
            and (r.opened_at, r.first_number) <= last.place
            and (r.last_at, r.last_number) >= first.place
        ]


async def _facts(session: AsyncSession, chat: Conversation, cited: Sequence[tuple[str, Collection[int]]]) -> _Facts:
    """*cited*: the kind and the messages of each suggestion."""
    numbers = {n for _kind, some in cited for n in some}
    if not numbers:
        return _Facts()
    clients, staff = await request_tracking.said(session, chat, Passage.number.in_(sorted(numbers)), ~only_in_file())
    facts = _Facts({m.number: m for m in clients}, {m.number for m in staff})
    named = [(kind, messages) for kind, some in cited if (messages := facts.named(some))]
    facts.requests = await request_tracking.overlapping(session, chat, [(m[0], m[-1]) for _kind, m in named])
    ended = [messages for kind, messages in named if kind != KIND_REQUEST]
    waiting = {r.id: r for messages in ended for r in facts.around(messages) if r.status == OPEN}
    facts.messages = await request_tracking.messages_by_request(session, chat, list(waiting.values()), most=READ_MAX)
    new = [messages for kind, messages in named if kind == KIND_REQUEST]
    broken = await request_tracking.interrupted(session, chat, new)
    facts.interrupted = {_key(m.number for m in new[position]) for position in broken}
    return facts


def _key(numbers: Iterable[int]) -> tuple[int, ...]:
    return tuple(sorted(numbers))


def _problem(kind: str, numbers: Collection[int], facts: _Facts) -> str | None:
    """Why the chat does not bear out a suggestion about *numbers* (any more), None when it does."""
    if any(n not in facts.clients and n not in facts.staff for n in numbers):
        return DROP_NOT_FOUND
    if any(n in facts.staff for n in numbers):
        return DROP_NOT_A_CLIENT
    messages = facts.named(numbers)
    if len({m.thread_id for m in messages}) > 1:
        return DROP_THREADS
    around = facts.around(messages)
    if kind == KIND_REQUEST:
        if around:
            return DROP_IN_REQUEST
        return DROP_BETWEEN if _key(numbers) in facts.interrupted else None
    if len(around) != 1 or around[0].status != OPEN:
        return DROP_NO_REQUEST
    return None if {m.number for m in facts.messages[around[0].id]} == set(numbers) else DROP_REQUEST_HAS_MORE


def _stands(suggestion: RequestSuggestion, facts: _Facts) -> bool:
    if _problem(suggestion.kind, suggestion.passage_numbers, facts) is not None:
        return False
    if suggestion.kind == KIND_REQUEST:
        return True
    return facts.around(facts.named(suggestion.passage_numbers))[0].id == suggestion.request_id


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


async def get(session: AsyncSession, chat: Conversation, suggestion_id: int) -> RequestSuggestion:
    """The suggestion, read afresh; 404 for a missing one and one of another chat alike."""
    suggestion = await session.scalar(
        select(RequestSuggestion)
        .where(RequestSuggestion.id == suggestion_id, RequestSuggestion.conversation_id == chat.id)
        .execution_options(populate_existing=True)
    )
    if suggestion is None:
        raise NotFoundError(_("Suggestion not found"))
    return suggestion


async def standing(session: AsyncSession, chat: Conversation) -> list[RequestSuggestion]:
    """The suggestions of the chat that wait for a decision and still stand, oldest first."""
    waiting = await _of_status(session, chat, PROPOSED)
    facts = await _facts(session, chat, [(s.kind, s.passage_numbers) for s in waiting])
    return [s for s in waiting if _stands(s, facts)]


async def decided(session: AsyncSession, chat: Conversation, status: str, limit: int) -> list[RequestSuggestion]:
    """The latest accepted or rejected suggestions of the chat, the last decided first."""
    rows = await session.scalars(
        select(RequestSuggestion)
        .where(RequestSuggestion.conversation_id == chat.id, RequestSuggestion.status == status)
        .order_by(RequestSuggestion.decided_at.desc(), RequestSuggestion.id.desc())
        .limit(limit)
    )
    return list(rows)


async def suggested_numbers(session: AsyncSession, chat: Conversation, kind: str, numbers: Collection[int]) -> set[int]:
    """Of the messages *numbers*, those a suggestion of *kind* is or was about; not one the chat moved past."""
    if not numbers:
        return set()
    stand = [s.id for s in await standing(session, chat)]
    rows = await session.scalars(
        select(RequestSuggestion.passage_numbers).where(
            RequestSuggestion.conversation_id == chat.id,
            RequestSuggestion.kind == kind,
            RequestSuggestion.passage_numbers.overlap(sorted(numbers)),
            or_(RequestSuggestion.status != PROPOSED, RequestSuggestion.id.in_(stand)),
        )
    )
    return {n for found in rows for n in found} & set(numbers)


async def _of_status(session: AsyncSession, chat: Conversation, status: str) -> list[RequestSuggestion]:
    rows = await session.scalars(
        select(RequestSuggestion)
        .where(RequestSuggestion.conversation_id == chat.id, RequestSuggestion.status == status)
        .order_by(RequestSuggestion.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


# ---------------------------------------------------------------------------
# Proposing
# ---------------------------------------------------------------------------


async def propose(
    session: AsyncSession, conversation: Conversation, items: Sequence[Proposed], stamp: Mapping[str, Any], actor: User
) -> list[RequestSuggestion | str]:
    """Store the *items* the chat bears out; for each, in order, its suggestion or why it was left out.

    *actor* manages the chat, for an agent also its person (404, 403). *stamp*: core's provenance columns.
    """
    chat = await requests.begin(session, conversation, actor)
    room = OPEN_MAX - await _drop_stale(session, chat)
    facts = await _facts(session, chat, [(item.kind, item.numbers) for item in items])
    texts = {m.number: _plain(m.text) for m in await messages_by_number(session, chat, sorted(facts.clients))}
    taken = {
        kind: await suggested_numbers(session, chat, kind, facts.clients) for kind in {item.kind for item in items}
    }
    results: list[RequestSuggestion | str] = []
    for item in items:
        problem = _problem(item.kind, item.numbers, facts) or _refusal(item, texts, taken[item.kind], room)
        if problem is not None:
            results.append(problem)
            continue
        suggestion = _row(chat, item, facts, stamp)
        session.add(suggestion)
        results.append(suggestion)
        taken[item.kind].update(item.numbers)
        room -= 1
    if any(isinstance(result, RequestSuggestion) for result in results):
        await requests.done(session, chat, actor)
    return results


def _plain(text: str) -> str:
    return normalise_space(strip_controls(text, keep_lines=False))


def _refusal(item: Proposed, texts: Mapping[int, str], taken: set[int], room: int) -> str | None:
    quote = _plain(item.quote)
    if not quote or not any(quote in texts[n] for n in item.numbers):
        return DROP_QUOTE
    if not taken.isdisjoint(item.numbers):
        return DROP_ALREADY_SUGGESTED
    return DROP_TOO_MANY if room <= 0 else None


def _row(chat: Conversation, item: Proposed, facts: _Facts, stamp: Mapping[str, Any]) -> RequestSuggestion:
    messages = facts.named(item.numbers)
    return RequestSuggestion(
        conversation_id=chat.id,
        kind=item.kind,
        passage_numbers=sorted(item.numbers),
        last_at=messages[-1].occurred_at,
        status=PROPOSED,
        request_id=None if item.kind == KIND_REQUEST else facts.around(messages)[0].id,
        origin=stamp["origin"],
        origin_detail=stamp["origin_detail"],
        proposed_by_id=stamp["created_by_id"],
        proposed_via_api_key_id=stamp["created_via_api_key_id"],
        proposed_agent_session_id=stamp["created_agent_session_id"],
        proposed_on_behalf_of_id=stamp["created_on_behalf_of_id"],
        proposed_autonomous=stamp["created_autonomous"],
    )


async def _drop_stale(session: AsyncSession, chat: Conversation) -> int:
    """Delete the open suggestions that no longer stand; how many are left."""
    waiting = await _of_status(session, chat, PROPOSED)
    facts = await _facts(session, chat, [(s.kind, s.passage_numbers) for s in waiting])
    gone = [s.id for s in waiting if not _stands(s, facts)]
    if gone:
        await session.execute(delete(RequestSuggestion).where(RequestSuggestion.id.in_(gone)))
    return len(waiting) - len(gone)


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


async def begin_decision(
    session: AsyncSession, conversation: Conversation, suggestion_id: int, actor: User
) -> tuple[Conversation, RequestSuggestion]:
    """The chat locked and the open suggestion; 409 for one that is decided."""
    chat = await requests.begin(session, conversation, actor)
    suggestion = await get(session, chat, suggestion_id)
    if suggestion.status != PROPOSED:
        messages = {
            ACCEPTED: _("This suggestion was already accepted."),
            REJECTED: _("This suggestion was already rejected."),
        }
        raise AppError(code=CODE_ALREADY_DECIDED, message=messages[suggestion.status], status_code=409)
    return chat, suggestion


async def accept(
    session: AsyncSession,
    chat: Conversation,
    suggestion: RequestSuggestion,
    decided_by: Mapping[str, Any],
    actor: User,
) -> Request:
    """Do what the suggestion says, in the transaction :func:`begin_decision` began; the request it is about.

    *decided_by*: the ``decided_*`` columns but the time.
    """
    facts = await _facts(session, chat, [(suggestion.kind, suggestion.passage_numbers)])
    if not _stands(suggestion, facts):
        raise AppError(
            code=CODE_STALE,
            message=_("The chat has changed since this was suggested; it does not apply any more"),
            status_code=409,
        )
    messages = facts.named(suggestion.passage_numbers)
    if suggestion.kind == KIND_REQUEST:
        request = await requests.open_suggested(session, chat, messages, _proposer(suggestion))
        suggestion.request_id = request.id
    else:
        [request] = facts.around(messages)
        await requests.dismiss_locked(session, chat, request, None, actor)
    await _decide(session, chat, suggestion, ACCEPTED, decided_by, actor)
    return request


async def reject(
    session: AsyncSession,
    chat: Conversation,
    suggestion: RequestSuggestion,
    decided_by: Mapping[str, Any],
    actor: User,
) -> None:
    """Keep the suggestion as rejected, so that the same is not proposed again."""
    await _decide(session, chat, suggestion, REJECTED, decided_by, actor)


async def _decide(
    session: AsyncSession,
    chat: Conversation,
    suggestion: RequestSuggestion,
    status: str,
    decided_by: Mapping[str, Any],
    actor: User,
) -> None:
    suggestion.status, suggestion.decided_at = status, datetime.now(UTC)
    for name, value in decided_by.items():
        setattr(suggestion, name, value)
    details = {"suggestion_id": suggestion.id, "suggestion": suggestion.kind, "decision": status}
    if suggestion.request_id is not None:
        details["request_id"] = suggestion.request_id
    await ports.journal().audit(session, chat, actor, EVENT_REQUEST_SUGGESTION_DECIDED, details)
    await requests.done(session, chat, actor)


def _proposer(suggestion: RequestSuggestion) -> dict[str, Any]:
    """The provenance of a request made from *suggestion*: the proposer's; who accepted it is on the suggestion."""
    return {
        "origin": suggestion.origin,
        "origin_detail": suggestion.origin_detail,
        "created_by_id": suggestion.proposed_by_id,
        "created_via_api_key_id": suggestion.proposed_via_api_key_id,
        "created_agent_session_id": suggestion.proposed_agent_session_id,
        "created_on_behalf_of_id": suggestion.proposed_on_behalf_of_id,
        "created_autonomous": suggestion.proposed_autonomous,
    }


async def confirmed_by(session: AsyncSession, request_ids: Collection[int]) -> dict[int, int]:
    """Who accepted the suggestion each of these requests was made from, by request id."""
    if not request_ids:
        return {}
    rows = await session.execute(
        select(RequestSuggestion.request_id, func.max(RequestSuggestion.decided_by_id))
        .where(
            RequestSuggestion.request_id.in_(sorted(request_ids)),
            RequestSuggestion.kind == KIND_REQUEST,
            RequestSuggestion.status == ACCEPTED,
            RequestSuggestion.decided_by_id.is_not(None),
        )
        .group_by(RequestSuggestion.request_id)
    )
    return {about: who for about, who in rows.tuples() if about is not None and who is not None}


# ---------------------------------------------------------------------------
# Following the chat
# ---------------------------------------------------------------------------


async def _messages_changed(
    session: AsyncSession,
    conversation: Conversation,
    changed: Sequence[IngestedMessage],
    removed: Sequence[IngestedMessage],
) -> None:
    """Open suggestions about messages whose words changed or went go too: they were made from the old words."""
    numbers = sorted({message.number for message in (*changed, *removed)})
    await session.execute(
        delete(RequestSuggestion).where(
            RequestSuggestion.conversation_id == conversation.id,
            RequestSuggestion.status == PROPOSED,
            RequestSuggestion.passage_numbers.overlap(numbers),
        )
    )


register_after_change(_messages_changed)
