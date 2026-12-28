"""Suggestions API: which messages of a chat look like a request or need no reply, and what issue a request is about.

A person decides on each suggestion; nothing here accepts one by itself. The
chat, and a request, are found as in :mod:`specivo.api.v1.conversation_requests`
(404 for who may not open the chat). Reading needs no more than that;
proposing, deciding and asking the project's model need
``manage_conversations`` (403). Without an AI provider and without an
embedding model every route here still answers, with ``available`` false.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.request import SuggestionOut, SuggestionsOut, SuggestionStatus
from specivo.core.constants import MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.chat_request import (
    SuggestedIssuesOut,
    SuggestionAcceptedOut,
    SuggestionOutcomeOut,
    SuggestionOutcomesOut,
    SuggestionRunOut,
    SuggestionsIn,
)
from specivo.services import chat_request_issues, request_suggested_issues, request_suggestion_run, request_suggestions
from specivo.services.ai_provider_service import AiProviderService
from specivo.services.conversation_lookup import find_chat
from specivo.services.permission_service import Permission

router = APIRouter(tags=["conversations"])
_lists = conversations.chat_request_list
_stored = conversations.request_suggestions

_PROJECT = "/projects/{project_key}"
_SUGGESTIONS = f"{_PROJECT}/conversations/chat/{{number}}/request-suggestions"
_MAX_BIGINT = 9_223_372_036_854_775_807

Id = Annotated[int, Path(gt=0, le=_MAX_BIGINT)]


@router.get(
    f"{_PROJECT}/conversation-requests/{{request_id}}/suggested-issues/",
    response_model=SuggestedIssuesOut,
)
async def suggested_issues(
    project_key: str,
    request_id: Id,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestedIssuesOut:
    """The project's issues nearest in meaning to the request, of those the caller may see."""
    chat = await chat_request_issues.find_chat_of(db, project_key, request_id, current_user)
    return await request_suggested_issues.suggested_issues(db, chat, request_id, current_user)


@router.get(f"{_SUGGESTIONS}/", response_model=SuggestionsOut)
async def list_suggestions(
    project_key: str,
    number: int,
    request: Request,
    suggestion_status: SuggestionStatus = Query("proposed", alias="status"),
    limit: int = Query(MAX_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT, description="For accepted and rejected ones"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestionsOut:
    """The suggestions that wait for a decision, oldest first, or the latest decided ones."""
    project, chat = await find_chat(db, project_key, number, current_user, request=request)
    if suggestion_status == "proposed":
        rows = await _stored.standing(db, chat)
    else:
        rows = await _stored.decided(db, chat, suggestion_status, limit)
    return SuggestionsOut(
        available=await AiProviderService().get(db, project.id) is not None,
        items=await _lists.suggestions_out(db, current_user, chat, rows),
    )


@router.post(f"{_SUGGESTIONS}/", response_model=SuggestionOutcomesOut)
async def propose_suggestions(
    project_key: str,
    number: int,
    data: SuggestionsIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestionOutcomesOut:
    """Propose suggestions as an agent (an API key; 403 for a person signed in). Each item is stored or dropped."""
    chat = await _managed(db, project_key, number, current_user, request)
    outcomes = await request_suggestions.propose(db, chat, data.items, current_user)
    kept = [outcome.suggestion for outcome in outcomes if outcome.suggestion is not None]
    shown = {out.id: out for out in await _lists.suggestions_out(db, current_user, chat, kept)}
    return SuggestionOutcomesOut(
        items=[
            SuggestionOutcomeOut(index=outcome.index, status="dropped", reason=outcome.reason)
            if outcome.suggestion is None
            else SuggestionOutcomeOut(index=outcome.index, status="proposed", suggestion=shown[outcome.suggestion.id])
            for outcome in outcomes
        ]
    )


@router.post(f"{_SUGGESTIONS}/run/", response_model=SuggestionRunOut, status_code=status.HTTP_202_ACCEPTED)
async def run_suggestions(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestionRunOut:
    """Ask the project's AI provider about the latest messages; the suggestions appear in the list when it is done.

    409 ``no_ai_provider`` when the project has none; 429 with ``Retry-After`` shortly after another run.
    """
    chat = await _managed(db, project_key, number, current_user, request)
    return SuggestionRunOut(queued=await request_suggestion_run.ask(db, chat, current_user))


@router.post(f"{_SUGGESTIONS}/{{suggestion_id}}/accept/", response_model=SuggestionAcceptedOut)
async def accept_suggestion(
    project_key: str,
    number: int,
    suggestion_id: Id,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestionAcceptedOut:
    """Make the messages a request, or dismiss the request that needs no reply.

    409 ``already_decided``, or ``suggestion_stale`` when the chat has changed since. An API key needs the
    project setting ``ai_agent_confirm`` and never accepts what its own account proposed (403).
    """
    chat = await _managed(db, project_key, number, current_user, request)
    suggestion, about = await request_suggestions.accept(db, chat, suggestion_id, current_user)
    [shown] = await _lists.suggestions_out(db, current_user, chat, [suggestion])
    return SuggestionAcceptedOut(suggestion=shown, request=await _lists.item_out(db, current_user, about, chat))


@router.post(f"{_SUGGESTIONS}/{{suggestion_id}}/reject/", response_model=SuggestionOut)
async def reject_suggestion(
    project_key: str,
    number: int,
    suggestion_id: Id,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SuggestionOut:
    """Leave everything as it is; the same is not suggested again."""
    chat = await _managed(db, project_key, number, current_user, request)
    suggestion = await request_suggestions.reject(db, chat, suggestion_id, current_user)
    [shown] = await _lists.suggestions_out(db, current_user, chat, [suggestion])
    return shown


async def _managed(
    db: AsyncSession, project_key: str, number: int, user: User, request: Request
) -> conversations.Conversation:
    _project, chat = await find_chat(db, project_key, number, user, Permission.MANAGE_CONVERSATIONS, request=request)
    return chat
