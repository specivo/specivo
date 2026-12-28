"""The suggestion ops of ``specivo_conversation_requests``: what an agent proposes about requests, and deciding.

They answer without words of the chat: a suggestion is its kind and the
numbers of the messages, which are read with ``specivo_read_conversation``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.core.exceptions import ValidationError
from specivo.mcp.tools.conversations import log_call, open_chat, parse_chat_ref
from specivo.mcp.tools.meeting_common import person
from specivo.services import request_suggestions
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.schemas.request import SuggestionOut
    from specivo.models.user import User

SUGGESTION_OPS: tuple[str, ...] = ("suggestions", "suggest", "accept_suggestion", "reject_suggestion")
_MEANS = {"request": "looks like a request", "no_reply_needed": "needs no reply"}


def _line(item: SuggestionOut) -> str:
    """``#4 p12, p13 looks like a request [proposed]; by agent Build Bot for Alex Kim``."""
    who = f"by {item.origin} {person(item.proposed_by)}" if item.proposed_by is not None else f"by {item.origin}"
    if item.on_behalf_of is not None:
        who += f" for {person(item.on_behalf_of)}"
    request = f" (request #{item.request_id})" if item.request_id is not None else ""
    return f"#{item.id} {numbers_text(item.passage_numbers)} {_MEANS[item.kind]}{request} [{item.status}]; {who}"


def numbers_text(numbers: list[int]) -> str:
    return ", ".join(f"p{n}" for n in numbers)


async def suggestion_op(
    session: AsyncSession, user: User, op: str, ref: str | None, suggestion_id: int | None, items: list[Any] | None
) -> str:
    """Run *op* on the suggestions of chat *ref*."""
    if not ref:
        raise ValidationError(message=f"op='{op}' needs ref", field="ref")
    parsed = parse_chat_ref(ref)
    permission = Permission.VIEW_CONVERSATIONS if op == "suggestions" else Permission.MANAGE_CONVERSATIONS
    _project, chat = await open_chat(session, user, parsed, permission)
    if op == "suggestions":
        answer = await _list(session, user, chat, parsed.text)
    elif op == "suggest":
        answer = await _suggest(session, user, chat, items)
    else:
        if suggestion_id is None:
            raise ValidationError(message=f"op='{op}' needs suggestion_id", field="suggestion_id")
        answer = await _decide(session, user, chat, op, suggestion_id)
    details = {} if suggestion_id is None else {"suggestion_id": suggestion_id}
    await log_call(session, user, "conversation_requests", chat.project_id, ref=parsed.text, op=op, **details)
    return answer


async def _list(session: AsyncSession, user: User, chat: conversations.Conversation, ref: str) -> str:
    rows = await conversations.request_suggestions.standing(session, chat)
    shown = await conversations.chat_request_list.suggestions_out(session, user, chat, rows)
    return "\n".join([f"Suggestions in {ref} that wait for a decision: {len(shown)}.", *map(_line, shown)])


async def _suggest(session: AsyncSession, user: User, chat: conversations.Conversation, items: list[Any] | None) -> str:
    if not items:
        raise ValidationError(message="op='suggest' needs items: [{kind, passage_numbers, quote}]", field="items")
    outcomes = await request_suggestions.propose(session, chat, items, user)
    stored = sum(outcome.suggestion is not None for outcome in outcomes)
    lines = [f"Suggested {stored} of {len(outcomes)}; nothing else was changed. A person accepts or rejects them."]
    for outcome in outcomes:
        if outcome.suggestion is None:
            lines.append(f"- item {outcome.index}: dropped, {outcome.reason}")
        else:
            lines.append(f"- item {outcome.index}: suggested #{outcome.suggestion.id}")
    return "\n".join(lines)


async def _decide(
    session: AsyncSession, user: User, chat: conversations.Conversation, op: str, suggestion_id: int
) -> str:
    if op == "reject_suggestion":
        await request_suggestions.reject(session, chat, suggestion_id, user)
        return f"Rejected #{suggestion_id}; the same is not suggested again."
    suggestion, request = await request_suggestions.accept(session, chat, suggestion_id, user)
    numbers = numbers_text(suggestion.passage_numbers)
    done = f"{numbers} is request" if suggestion.kind == "request" else f"{numbers}: dismissed request"
    return f"Accepted #{suggestion_id}. {done} #{request.id} [{request.status}]."
