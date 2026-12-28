"""Suggestions about the requests of a chat: who may propose, and who may decide.

The router (or MCP tool) has found the chat as every conversations route does
(``conversation_lookup.find_chat``: 404 for a chat the caller may not open,
for an agent also its person), with ``manage_conversations`` for a write.

**Proposing** (:func:`propose`) is for agents: a call through an API key. A
person signed in marks or dismisses instead (403 ``suggestion_needs_agent``).
The project's own model proposes from its run (``request_suggestion_run``). An
item is ``{kind, passage_numbers, quote}``, untrusted: checked on its own
against :data:`ITEM_SCHEMA`, then against the chat
(``conversations/services/request_suggestions``). A bad one is dropped and
reported, the others are stored. Nothing else changes.

**Deciding** (:func:`accept`, :func:`reject`) is for a person signed in.
Through an API key or a login token it needs the project setting
``ai_agent_confirm``, and nobody accepts through a key what its own account
proposed (403 ``agent_accept_not_allowed``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.services import acting_principal, chat_links
from specivo.services.provenance import agent_confirm_allowed, confirmation_stamp, stamp

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

_suggestions = conversations.request_suggestions

CODE_NEEDS_AGENT = "suggestion_needs_agent"
CODE_ACCEPT_NOT_ALLOWED = "agent_accept_not_allowed"
DROP_INVALID = "invalid"
#: How many items one call may hold.
BATCH_MAX = 50
QUOTE_MAX = 1000

#: What an item says besides its kind; the answer of a model is checked against the same.
ITEM_FIELDS: dict[str, Any] = {
    "passage_numbers": {
        "type": "array",
        "minItems": 1,
        "maxItems": _suggestions.CITED_MAX,
        "items": {"type": "integer", "minimum": 1, "maximum": 2_147_483_647},
    },
    "quote": {"type": "string", "minLength": 1, "maxLength": QUOTE_MAX},
}
ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["kind", "passage_numbers", "quote"],
    "additionalProperties": False,
    "properties": {"kind": {"enum": ["request", "no_reply_needed"]}, **ITEM_FIELDS},
}
_ITEM = Draft202012Validator(ITEM_SCHEMA)


@dataclass(frozen=True, slots=True)
class Outcome:
    """What became of one item: its suggestion, or why it was dropped."""

    index: int
    suggestion: conversations.RequestSuggestion | None = None
    reason: str | None = None


async def propose(
    session: AsyncSession, chat: conversations.Conversation, items: Sequence[Any], actor: User
) -> list[Outcome]:
    """Store the items of an agent that hold; one outcome per item, in order."""
    if not acting_principal.through_key(actor.id):
        raise AppError(
            code=CODE_NEEDS_AGENT,
            message=_("Suggestions come from an agent or the project's model; mark or dismiss it yourself instead"),
            status_code=403,
        )
    if not 0 < len(items) <= BATCH_MAX:
        raise ValidationError(_("1 to %(n)d items in one call") % {"n": BATCH_MAX}, field="items")
    return await store(session, chat, items, stamp(actor).columns(), actor)


async def store(
    session: AsyncSession,
    chat: conversations.Conversation,
    items: Sequence[Any],
    made_by: dict[str, Any],
    actor: User,
) -> list[Outcome]:
    """:func:`propose` with the provenance *made_by*; *actor* is who must be able to manage the chat."""
    good = {i: _item(raw) for i, raw in enumerate(items) if _ITEM.is_valid(raw)}
    results = await _suggestions.propose(session, chat, list(good.values()), made_by, actor)
    outcomes = {
        i: Outcome(i, reason=result) if isinstance(result, str) else Outcome(i, suggestion=result)
        for i, result in zip(good, results, strict=True)
    }
    return [outcomes.get(i) or Outcome(i, reason=DROP_INVALID) for i in range(len(items))]


def _item(raw: dict[str, Any]) -> conversations.SuggestedRequest:
    # JSON Schema counts 3.0 as an integer.
    numbers = tuple(sorted({int(n) for n in raw["passage_numbers"]}))
    return conversations.SuggestedRequest(kind=raw["kind"], numbers=numbers, quote=raw["quote"])


async def accept(
    session: AsyncSession, conversation: conversations.Conversation, suggestion_id: int, actor: User
) -> tuple[conversations.RequestSuggestion, conversations.ChatRequest]:
    """Do what the suggestion says; it and the request it is about."""
    chat, suggestion = await _suggestions.begin_decision(session, conversation, suggestion_id, actor)
    await _require_may_decide(session, chat, actor)
    if acting_principal.through_key_or_token(actor.id) and _is_own(suggestion, actor):
        raise _refused(_("A suggestion cannot be accepted by the agent that made it"))
    request = await _suggestions.accept(session, chat, suggestion, _decided_by(actor), actor)
    if suggestion.kind == "request":
        await chat_links.settle(session, chat, suggestion.passage_numbers, actor)
    return suggestion, request


async def reject(
    session: AsyncSession, conversation: conversations.Conversation, suggestion_id: int, actor: User
) -> conversations.RequestSuggestion:
    chat, suggestion = await _suggestions.begin_decision(session, conversation, suggestion_id, actor)
    await _require_may_decide(session, chat, actor)
    await _suggestions.reject(session, chat, suggestion, _decided_by(actor), actor)
    return suggestion


async def _require_may_decide(session: AsyncSession, chat: conversations.Conversation, actor: User) -> None:
    if not acting_principal.through_key_or_token(actor.id):
        return
    project = await session.get(Project, chat.project_id, populate_existing=True)
    if project is None or not agent_confirm_allowed(project.settings):
        raise _refused(_("This project does not let agents accept or reject suggestions; a person does it"))


def _is_own(suggestion: conversations.RequestSuggestion, actor: User) -> bool:
    """Whether the key or the account of this call proposed it: another key of an account is the same agent."""
    principal = acting_principal.principal_for(actor.id)
    key_id = principal.api_key_id if principal is not None else None
    return suggestion.proposed_by_id == actor.id or (
        key_id is not None and key_id == suggestion.proposed_via_api_key_id
    )


def _refused(message: str) -> AppError:
    return AppError(code=CODE_ACCEPT_NOT_ALLOWED, message=message, status_code=403)


def _decided_by(actor: User) -> dict[str, Any]:
    who = confirmation_stamp(actor)
    by_key = "api_key" if who.confirmed_via_api_key_id is not None else "browser"
    return {
        "decided_channel": "login_token" if who.confirmed_channel_unknown else by_key,
        "decided_by_id": who.confirmed_by_id,
        "decided_via_api_key_id": who.confirmed_via_api_key_id,
        "decided_on_behalf_of_id": who.confirmed_on_behalf_of_id,
    }
