"""Conversations API: a project's chats, their members, messages, history and redactions.

All routes are under ``/projects/{key}/conversations/``; a chat is
``/chat/{number}/``. With the conversations module off, or without
``view_conversations``, every route answers 404, administrators included for
a switched-off module. A chat the caller may not open is 404 too, and is left
out of the list and its total: a ``members`` chat is open to its members, its
author and administrators only (a project manager is not one). An agent
acting for a person opens only what that person may open too
(``specivo.conversations.access``).

Writes need ``manage_conversations`` (deleting: ``delete_conversations``) and
answer 403 without it. Changing who the owners are, or a chat's ``access``,
is for its owners and administrators (403). Redacting needs a signed-in session besides (403
``api_key_not_allowed`` for any API key); what was hidden is shown only to a
signed-in global or project administrator who may open the chat.

A meeting's conversation is not listed here: it is read through its meeting.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.chat_people import ChatPersonIn, ChatPersonOut
from specivo.conversations.schemas.conversation import (
    ConversationCreate,
    ConversationKind,
    ConversationListItem,
    ConversationOut,
    ConversationStatus,
    ConversationUpdate,
    MembersReplace,
    MessageOut,
)
from specivo.conversations.schemas.source import ConnectCodeCreate, ConnectCodeOut
from specivo.conversations.schemas.transcript_review import PassageRedactIn, PassageRedactionOut, PassageRevisionOut
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.rate_limit import rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.chat_request import ChatMessageDeleteOut, ChatMessageRedactOut
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.passage_link import QuoteCopiesOut
from specivo.services import chat_quote_copies
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.meeting_service import date_bounds, parse_when
from specivo.services.permission_service import Permission

router = APIRouter(tags=["conversations"])
_chats = conversations.ConversationService()
_revisions = conversations.RevisionReader()

_BASE = "/projects/{project_key}/conversations"
_CHAT = f"{_BASE}/chat/{{number}}"
#: Answers that may carry redacted text are kept by no cache.
_NO_STORE = "private, no-store"
#: The largest value of an integer column: a larger one is 422, not a database error.
_MAX_INT = 2_147_483_647
_MAX_BIGINT = 9_223_372_036_854_775_807


def _list_filters(
    kind: ConversationKind | None = Query(None),
    client: int | None = Query(None, gt=0, le=_MAX_INT, description="A client id: conversations held with them"),
    conversation_status: ConversationStatus | None = Query(None, alias="status"),
    q: str | None = Query(None, max_length=200, description="Words in the title"),
    date_from: str | None = Query(
        None, alias="from", max_length=40, description="Last active on or after: a day or an instant"
    ),
    date_to: str | None = Query(
        None, alias="to", max_length=40, description="Last active up to: a day (inclusive) or an instant"
    ),
    current_user: User = Depends(get_current_user),
) -> conversations.ConversationFilters:
    """The list filters; a day counts in the caller's time zone."""
    since, until = date_bounds(parse_when(date_from, "from"), parse_when(date_to, "to"), current_user)
    return conversations.ConversationFilters(
        kind=kind, client_id=client, status=conversation_status, q=q, since=since, until=until
    )


def _message_filters(
    from_number: int | None = Query(None, gt=0, le=_MAX_INT, description="Start at this message"),
    since: str | None = Query(None, max_length=40, description="Sent on or after: a day or an instant"),
    until: str | None = Query(None, max_length=40, description="Sent up to: a day (inclusive) or an instant"),
    thread: int | None = Query(None, gt=0, le=_MAX_BIGINT, description="Only this thread (its id)"),
    main: bool = Query(False, description="Only messages outside every thread"),
    speaker: str | None = Query(None, max_length=200, description="Only this name in the chat, as written"),
    q: str | None = Query(
        None, max_length=200, description="Words in the text, or in the text or name of an attachment"
    ),
    order: str = Query("time", pattern="^(time|number)$", description="By time sent, or by number (order of arrival)"),
    current_user: User = Depends(get_current_user),
) -> conversations.MessageFilters:
    """The message filters; a day counts in the caller's time zone."""
    start, end = date_bounds(parse_when(since, "since"), parse_when(until, "until"), current_user)
    return conversations.MessageFilters(
        from_number=from_number,
        since=start,
        until=end,
        thread_id=thread,
        main_only=main,
        speaker=speaker,
        q=q,
        by_number=order == "number",
    )


@router.get(f"{_BASE}/", response_model=PaginatedResponse[ConversationListItem])
async def list_conversations(
    project_key: str,
    request: Request,
    filters: conversations.ConversationFilters = Depends(_list_filters),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[ConversationListItem]:
    """The project's chats and mail conversations the caller may open, latest activity first."""
    project = await find_project(db, project_key, current_user, request=request)
    rows, total = await _chats.list_for_reader(db, project.id, current_user, filters, offset, limit)
    items = await _chats.items_out(db, project.key, rows, current_user)
    return PaginatedResponse[ConversationListItem](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
async def create_conversation(
    project_key: str,
    data: ConversationCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    """A new chat, open to its members only unless ``access`` says ``project``; the caller is its first owner."""
    project = await find_project(db, project_key, current_user, Permission.MANAGE_CONVERSATIONS, request=request)
    chat = await _chats.create(db, project.id, data, current_user)
    return await _chats.to_out(db, project.key, chat, current_user)


@router.post(f"{_BASE}/connect-codes/", response_model=ConnectCodeOut, status_code=status.HTTP_201_CREATED)
async def create_connect_code(
    project_key: str,
    request: Request,
    response: Response,
    data: ConnectCodeCreate | None = None,
    current_user: User = Depends(get_current_user),
    _rl: None = Depends(rate_limit("chat_connect_code", max_requests=10, window_seconds=60)),
    db: AsyncSession = DB_SESSION,
) -> ConnectCodeOut:
    """A code that connects one chat to this project: send it to the bot there within 30 minutes.

    The caller becomes the chat's author and first owner. The code is shown this once.
    """
    response.headers["Cache-Control"] = _NO_STORE
    project = await find_project(db, project_key, current_user, Permission.MANAGE_CONVERSATIONS, request=request)
    return await conversations.create_connect_code(db, project.id, data or ConnectCodeCreate(), current_user)


@router.get(f"{_CHAT}/", response_model=ConversationOut)
async def get_chat(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    # Chat history import clients poll this endpoint for the job's progress.
    project, chat = await find_chat(db, project_key, number, current_user, request=request)
    return await _chats.to_out(db, project.key, chat, current_user)


@router.patch(f"{_CHAT}/", response_model=ConversationOut)
async def update_chat(
    project_key: str,
    number: int,
    data: ConversationUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    """Change the title, who may open it, the status (``archived`` puts it away) or how long messages are kept."""
    project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    chat = await _chats.update(db, chat, data, current_user)
    await db.refresh(chat)
    return await _chats.to_out(db, project.key, chat, current_user)


@router.delete(f"{_CHAT}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_chat(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete the chat with its messages, history and redactions, for good; 409 while a legal hold keeps it.

    When text of it is hidden and not purged: only a global or project
    administrator signed in in a browser (403), as for a purge.
    """
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.DELETE_CONVERSATIONS, request=request
    )
    await _chats.delete(db, chat, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _hold(
    db: AsyncSession, project_key: str, number: int, user: User, request: Request, *, held: bool
) -> ConversationOut:
    project, chat = await find_chat(db, project_key, number, user, Permission.MANAGE_PROJECT, request=request)
    chat = await conversations.set_legal_hold(db, chat, user, held=held)
    await db.refresh(chat)
    return await _chats.to_out(db, project.key, chat, user)


@router.put(f"{_CHAT}/legal-hold/", response_model=ConversationOut)
async def set_legal_hold(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    """Keep the chat whatever its retention says, and refuse to delete it. Needs ``manage_project`` (403)."""
    return await _hold(db, project_key, number, current_user, request, held=True)


@router.delete(f"{_CHAT}/legal-hold/", response_model=ConversationOut)
async def clear_legal_hold(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    """Let retention apply again: the next daily run deletes what is past it. Needs ``manage_project`` (403)."""
    return await _hold(db, project_key, number, current_user, request, held=False)


@router.put(f"{_CHAT}/members/", response_model=ConversationOut)
async def replace_members(
    project_key: str,
    number: int,
    data: MembersReplace,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ConversationOut:
    """Replace the whole member list; 422 when the last owner would go, 403 when somebody who is
    neither an owner nor an administrator changes the owners. Members shown as "Someone" stay.
    """
    project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    chat = await _chats.replace_members(db, chat, data, current_user)
    return await _chats.to_out(db, project.key, chat, current_user)


@router.get(f"{_CHAT}/people/", response_model=PaginatedResponse[ChatPersonOut])
async def list_people(
    project_key: str,
    number: int,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[ChatPersonOut]:
    """Who wrote in the chat, in the order of their first messages, and who each of them is.

    With ``manage_conversations`` also the accounts' ids at the source, and people of the same name as suggestions.
    """
    _project, chat = await find_chat(db, project_key, number, current_user, request=request)
    items, total = await conversations.chat_people.list_people(db, chat, current_user, offset, limit)
    return PaginatedResponse[ChatPersonOut](total_count=total, offset=offset, limit=limit, items=items)


@router.patch(f"{_CHAT}/people/{{speaker_id}}/", response_model=ChatPersonOut)
async def map_person(
    project_key: str,
    number: int,
    speaker_id: Annotated[int, Path(gt=0, le=_MAX_BIGINT)],
    data: ChatPersonIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ChatPersonOut:
    """Say who a speaker is: a user, an external participant or nobody. It lets nobody into the chat.

    An external participant is remembered: the same account is mapped to them in the project's next chats.
    """
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    return await conversations.chat_people.map_person(db, chat, speaker_id, data, current_user)


@router.get(f"{_CHAT}/passages/", response_model=PaginatedResponse[MessageOut])
async def list_messages(
    project_key: str,
    number: int,
    request: Request,
    filters: conversations.MessageFilters = Depends(_message_filters),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[MessageOut]:
    """The chat's messages by time (or by number); redacted text reads ``[redacted]``, a deleted
    message ``[deleted]``.
    """
    _project, chat = await find_chat(db, project_key, number, current_user, request=request)
    items, total = await conversations.list_messages(db, chat, current_user, filters, offset, limit)
    return PaginatedResponse[MessageOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get(f"{_CHAT}/revisions/", response_model=PaginatedResponse[PassageRevisionOut])
async def list_revisions(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    passage: int | None = Query(None, gt=0, le=_MAX_INT, description="Only the changes of this message"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[PassageRevisionOut]:
    """The history of the chat's messages, oldest first."""
    response.headers["Cache-Control"] = _NO_STORE  # may carry redacted text for an administrator
    _project, chat = await find_chat(db, project_key, number, current_user, request=request)
    items, total = await _revisions.list_for_reader(db, chat, current_user, passage=passage, offset=offset, limit=limit)
    return PaginatedResponse[PassageRevisionOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_CHAT}/passages/{{passage_number}}/redact/", response_model=ChatMessageRedactOut)
async def redact_message(
    project_key: str,
    number: int,
    passage_number: int,
    request: Request,
    response: Response,
    data: PassageRedactIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ChatMessageRedactOut:
    """Hide a span of a message (``start``, ``end``), or all of it, and its history from all but administrators.

    ``quote_copies``: the issues that still hold a copy of the message, those the caller may see by name,
    the others as a count.
    """
    response.headers["Cache-Control"] = _NO_STORE
    # The service refuses any API key after this check, so a probe of a hidden chat is audited.
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    return await chat_quote_copies.redact(db, chat, passage_number, data or PassageRedactIn(), current_user)


@router.delete(f"{_CHAT}/passages/{{passage_number}}/", response_model=ChatMessageDeleteOut)
async def delete_message(
    project_key: str,
    number: int,
    passage_number: Annotated[int, Path(gt=0, le=_MAX_INT)],
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ChatMessageDeleteOut:
    """Delete a message for good, with its history and attachments, also from administrators.

    A message with hidden text only by an administrator signed in in a browser, as for purging a redaction.
    Its number stays and reads ``[deleted]``; the source cannot bring it back. Deleting it again changes nothing.
    ``quote_copies``: the issues that still hold a copy of it, as for a redaction.
    """
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    return await chat_quote_copies.delete(db, chat, passage_number, current_user)


@router.get(f"{_CHAT}/quote-copies/", response_model=QuoteCopiesOut)
async def list_quote_copies(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> QuoteCopiesOut:
    """The issues that still hold a copy of messages hidden or deleted in the chat, also at its source.

    For those who manage the chat (403); issues the caller may not see are only counted.
    """
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    return await chat_quote_copies.copies_of_hidden(db, chat, current_user)


@router.get(f"{_CHAT}/redactions/", response_model=PaginatedResponse[PassageRedactionOut])
async def list_redactions(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[PassageRedactionOut]:
    """The chat's redactions, oldest first; the hidden text only for a signed-in administrator."""
    response.headers["Cache-Control"] = _NO_STORE  # the hidden text, for an administrator
    _project, chat = await find_chat(db, project_key, number, current_user, request=request)
    items, total = await conversations.redactions_for_reader(db, chat, current_user, offset=offset, limit=limit)
    return PaginatedResponse[PassageRedactionOut](total_count=total, offset=offset, limit=limit, items=items)
