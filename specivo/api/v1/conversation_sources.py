"""Conversation sources API: the bot services that send chats, and what they send.

**Administrators** set sources up: ``GET`` and ``POST
/conversation-sources/``, ``GET`` and ``PATCH /conversation-sources/{id}/``
(``status: paused`` stops it, except for deletions). ``GET .../links/`` lists the accounts of a
source that belong to a user; ``PUT`` and ``DELETE
.../links/{external_user_id}/`` set and remove one.

**The bot service** uses the API key of the source's service account; to
anybody else, administrators included, the source is 404 there:

- ``PUT .../chats/{external_chat_id}/``: what the platform says about a chat,
  with a connect code the first time (404 ``chat_not_connected`` without one,
  422 ``connect_code_invalid``);
- ``POST .../chats/{external_chat_id}/events/``: a batch of messages, answered
  200 with one result per event. Sending the same again is safe. Until a
  chat has its recording notice it is 422 ``notice_required``;
- ``GET`` and ``PUT .../cursor/``: the bot's reading position (409
  ``cursor_conflict``);
- ``GET .../chats/``: the chats it feeds;
- ``GET .../notice/``: the recording notice to post and pin in a chat;
- ``POST .../links/check/``: whose link code an account sent, and ``POST
  .../links/``: link the account to them (422 ``link_code_invalid``, 409
  ``account_already_linked`` from both; they share one limit);
- ``POST .../identities/{external_user_id}/preferences/``: whether the person
  behind an account wants to be recorded. An administrator sets the same with
  ``PUT``.

All but the last four need ``ingest_conversations`` in the chat's project (403), and a
service account that works for a person needs that person to hold it too (403
``on_behalf_of_not_permitted``). Calls are limited per source (429). The body
of a batch is read after these checks, with no database connection held, and
they are made again before anything is stored. Nothing here returns a
message.
"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status

from specivo.api.v1.admin import require_admin_api, require_admin_session_api
from specivo.api.v1.ingest_common import bad_batch, read_body
from specivo.conversations import api as conversations
from specivo.conversations.schemas.chat_people import (
    AccountLinkedOut,
    AccountLinkIn,
    AccountLinkSet,
    LinkCodeCheckedOut,
    RecordingPreferenceIn,
    RecordingPreferenceOut,
    SourceAccountOut,
)
from specivo.conversations.schemas.ingest import (
    EXTERNAL_ID_MAX,
    MAX_BODY_BYTES,
    MAX_EVENTS,
    ChatUpsert,
    ConnectedChatOut,
    CursorOut,
    CursorPut,
    EventsIn,
    EventsOut,
    SourceChatOut,
)
from specivo.conversations.schemas.notice import NoticeOut
from specivo.conversations.schemas.source import SourceCreate, SourceOut, SourceUpdate
from specivo.core.config import get_settings
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DbSession
from specivo.core.exceptions import AppError
from specivo.core.ingest_contract import too_deep
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.services import conversation_partitions, request_credentials

router = APIRouter(prefix="/conversation-sources", tags=["conversations"])
_sources = conversations.SourceService()

#: The longest a batch may take to arrive (408 after it).
BODY_READ_SECONDS = 60.0
_MODES = ("live", "backfill")
_CHAT = "/{source_id}/chats/{external_chat_id}"

Admin = Annotated[User, Depends(require_admin_api)]
#: For what lets somebody in: signed in with a browser, no API key or login token.
AdminInBrowser = Annotated[User, Depends(require_admin_session_api)]
SourceId = Annotated[int, Path(gt=0, le=9_223_372_036_854_775_807)]
ChatId = Annotated[
    str,
    Path(
        min_length=1, max_length=EXTERNAL_ID_MAX, pattern=r"^[^\x00-\x1f\x7f]+$", description="As the source names it"
    ),
]
AccountId = ChatId
#: Link codes a source may try in a minute.
LINKS_PER_MINUTE = 30


async def _sender(
    source_id: SourceId,
    request: Request,
    response: Response,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> User:
    """The source's own service account (404), within the source's call limit (429)."""
    source = await conversations.open_source_for_sender(db, source_id, current_user, active=False)
    limit = get_settings().conversation_ingest_rate_limit_per_minute
    await enforce_rate_limit(request, response, "conversation_ingest", limit, 60, identifier=f"source:{source.id}")
    return current_user


Sender = Annotated[User, Depends(_sender, scope="function")]


# ---------------------------------------------------------------------------
# Administrators
# ---------------------------------------------------------------------------


@router.get("/", response_model=PaginatedResponse[SourceOut])
async def list_sources(
    db: DbSession,
    admin: Admin,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> PaginatedResponse[SourceOut]:
    """Every source, oldest first."""
    rows, total = await _sources.list_all(db, offset, limit)
    items = await _sources.to_out(db, rows, admin)
    return PaginatedResponse[SourceOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post("/", response_model=SourceOut, status_code=status.HTTP_201_CREATED)
async def create_source(data: SourceCreate, db: DbSession, admin: Admin) -> SourceOut:
    """Set up a bot service: its service account is the only one that may send for it."""
    source = await _sources.create(db, data, admin)
    conversation_partitions.ensure_soon(db)  # chats are in use from now on
    return (await _sources.to_out(db, [source], admin))[0]


@router.get("/{source_id}/", response_model=SourceOut)
async def get_source(source_id: SourceId, db: DbSession, admin: Admin) -> SourceOut:
    return (await _sources.to_out(db, [await _sources.get(db, source_id)], admin))[0]


@router.patch("/{source_id}/", response_model=SourceOut)
async def update_source(source_id: SourceId, data: SourceUpdate, db: DbSession, admin: Admin) -> SourceOut:
    """Change the name, the service account or the settings, or pause the source and start it again."""
    return (await _sources.to_out(db, [await _sources.update(db, source_id, data, admin)], admin))[0]


@router.get("/{source_id}/links/", response_model=PaginatedResponse[SourceAccountOut])
async def list_links(
    source_id: SourceId,
    db: DbSession,
    admin: Admin,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> PaginatedResponse[SourceAccountOut]:
    """The accounts of the source that belong to a user, oldest link first."""
    items, total = await conversations.chat_accounts.list_linked(db, source_id, admin, offset, limit)
    return PaginatedResponse[SourceAccountOut](total_count=total, offset=offset, limit=limit, items=items)


@router.put("/{source_id}/links/{external_user_id}/", response_model=SourceAccountOut)
async def set_link(
    source_id: SourceId, external_user_id: AccountId, data: AccountLinkSet, db: DbSession, admin: AdminInBrowser
) -> SourceAccountOut:
    """Say whose an account is, in place of whoever it was; the user becomes a member of the chats it writes in."""
    return await conversations.chat_accounts.set_link(db, source_id, external_user_id, data.user_id, admin)


@router.delete("/{source_id}/links/{external_user_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def remove_link(source_id: SourceId, external_user_id: AccountId, db: DbSession, admin: Admin) -> Response:
    """Remove a link and the memberships it gave."""
    await conversations.chat_accounts.remove_link(db, source_id, external_user_id, admin)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/{source_id}/identities/{external_user_id}/preferences/", response_model=RecordingPreferenceOut)
async def set_recording(
    source_id: SourceId, external_user_id: AccountId, data: RecordingPreferenceIn, db: DbSession, admin: AdminInBrowser
) -> RecordingPreferenceOut:
    """Say whether what an account sends is stored. `false` also records an erased person's account again."""
    return await conversations.chat_accounts.set_recorded(db, source_id, external_user_id, data.do_not_record, admin)


# ---------------------------------------------------------------------------
# The bot service
# ---------------------------------------------------------------------------


async def _code_sender(source_id: SourceId, request: Request, response: Response, sender: Sender) -> User:
    """The sender, within one limit over all calls that take a link code: checking is no cheaper way to guess one."""
    await enforce_rate_limit(
        request, response, "chat_account_link", LINKS_PER_MINUTE, 60, identifier=f"source:{source_id}"
    )
    return sender


CodeSender = Annotated[User, Depends(_code_sender, scope="function")]


@router.post("/{source_id}/links/check/", response_model=LinkCodeCheckedOut)
async def check_link_code(
    source_id: SourceId, data: AccountLinkIn, db: DbSession, sender: CodeSender
) -> LinkCodeCheckedOut:
    """Whose the link code is, without using it up: show the name to the sender and link only after a yes."""
    return await conversations.chat_accounts.check_code(db, source_id, data, sender)


@router.post("/{source_id}/links/", response_model=AccountLinkedOut)
async def link_account(source_id: SourceId, data: AccountLinkIn, db: DbSession, sender: CodeSender) -> AccountLinkedOut:
    """Link the account that sent the bot a link code to the person who made the code.

    Send the id of the account the message came from, never one named in a text.
    """
    return await conversations.chat_accounts.link_with_code(db, source_id, data, sender)


@router.post("/{source_id}/identities/{external_user_id}/preferences/", response_model=RecordingPreferenceOut)
async def tell_preference(
    source_id: SourceId, external_user_id: AccountId, data: RecordingPreferenceIn, db: DbSession, sender: Sender
) -> RecordingPreferenceOut:
    """The person asked the bot not to be recorded, or to be recorded again; what was stored before stays.

    Send the id of the account that asked. The answer says what holds now.
    """
    return await conversations.chat_accounts.ask_not_to_record(
        db, source_id, external_user_id, data.do_not_record, sender
    )


@router.get("/{source_id}/chats/", response_model=PaginatedResponse[SourceChatOut])
async def list_chats(
    source_id: SourceId,
    db: DbSession,
    sender: Sender,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> PaginatedResponse[SourceChatOut]:
    """The connected chats of this source in the projects the caller may send messages in."""
    items, total = await conversations.list_source_chats(db, source_id, sender, offset, limit)
    return PaginatedResponse[SourceChatOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get("/{source_id}/notice/", response_model=NoticeOut)
async def get_notice(
    source_id: SourceId,
    db: DbSession,
    sender: Sender,
    lang: Annotated[str | None, Query(max_length=35, description="The chat's language, such as th or pt-BR")] = None,
) -> NoticeOut:
    """The notice to post and pin, in that language or else the instance's; 409 ``notice_incomplete``."""
    return await conversations.notice_for_source(db, source_id, lang, sender)


@router.put(f"{_CHAT}/", response_model=ConnectedChatOut, responses={201: {"model": ConnectedChatOut}})
async def upsert_chat(
    source_id: SourceId, external_chat_id: ChatId, data: ChatUpsert, response: Response, db: DbSession, sender: Sender
) -> ConnectedChatOut:
    """Tell what the platform says about a chat; 201 when a connect code connected it, else 200."""
    chat, created = await conversations.upsert_source_chat(db, source_id, external_chat_id, data, sender)
    if created:
        response.status_code = status.HTTP_201_CREATED
    return chat


@router.get(f"{_CHAT}/cursor/", response_model=CursorOut)
async def get_cursor(source_id: SourceId, external_chat_id: ChatId, db: DbSession, sender: Sender) -> CursorOut:
    return CursorOut(cursor=await conversations.read_cursor(db, source_id, external_chat_id, sender))


@router.put(f"{_CHAT}/cursor/", response_model=CursorOut)
async def put_cursor(
    source_id: SourceId, external_chat_id: ChatId, data: CursorPut, db: DbSession, sender: Sender
) -> CursorOut:
    """Store the cursor while the current one is ``expected``, as last read; 409 ``cursor_conflict`` otherwise."""
    return CursorOut(cursor=await conversations.store_cursor(db, source_id, external_chat_id, data, sender))


def _read_batch(raw: bytes) -> tuple[list[Any], str]:
    """The events (each still unchecked) and the mode of a body; 400 for one that is no batch, 422 for too many."""
    try:
        body = json.loads(raw)
    except ValueError, RecursionError:
        raise bad_batch("The body is not valid JSON", code="invalid_json") from None
    if too_deep(body):
        raise bad_batch("The body is nested too deeply")
    if not isinstance(body, dict) or not isinstance(body.get("events"), list):
        raise bad_batch("The body must be a JSON object with a list of events", "events")
    mode = body.get("mode", "live")
    if not isinstance(mode, str) or mode not in _MODES:
        raise bad_batch("The mode is live or backfill", "mode")
    if len(body["events"]) > MAX_EVENTS:
        raise AppError(
            code="too_many_events",
            message=f"A batch holds at most {MAX_EVENTS} events",
            status_code=422,
            field="events",
        )
    return body["events"], mode


@router.post(
    f"{_CHAT}/events/",
    response_model=EventsOut,
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": EventsIn.model_json_schema()}}}
    },
    responses={
        400: {"description": "invalid_json or invalid_batch: the body is no batch"},
        404: {"description": "The source is not the caller's, or chat_not_connected"},
        409: {"description": "source_paused, conversation_paused or conversation_archived: the batch has no deletion"},
        413: {"description": "batch_too_large: over 1 MiB"},
        422: {"description": "too_many_events: over 500; notice_required: the chat has no recording notice yet"},
        408: {"description": "request_timeout: the body took over a minute"},
        429: {"description": "rate_limit_exceeded or conversation_busy, with Retry-After"},
    },
)
async def ingest_events(
    source_id: SourceId, external_chat_id: ChatId, request: Request, db: DbSession, sender: Sender
) -> EventsOut:
    """Store a batch of events: ``{"mode": "live", "events": [...]}``, one result per event in the same order.

    A ``message`` is a message's whole state; an edit is the same event with a
    higher ``version``. ``delete``, ``reaction`` and ``member`` say what else
    happened in the chat. Send a batch again after any failure: what is stored
    already answers ``duplicate``. One bad event is ``invalid`` with its
    fields, the others are stored. While the source or the chat is paused, or
    the chat is archived, ``delete`` events are applied and the others of their batch are
    ``paused``; a batch with no ``delete`` is 409. The same goes for a chat
    without a recording notice (422), until a ``notice`` event reports one.
    """
    source = await conversations.open_source_for_sender(db, source_id, sender, active=False)
    await conversations.open_chat_for_events(db, source, external_chat_id, sender)
    await conversations.release_connection(db)  # no pooled connection is held while the body arrives
    try:
        async with asyncio.timeout(BODY_READ_SECONDS):
            body = await read_body(request, MAX_BODY_BYTES)
    except TimeoutError:
        raise AppError(code="request_timeout", message="The body took too long to arrive", status_code=408) from None
    events, mode = _read_batch(body)
    await request_credentials.recheck_caller(db, sender, request, hold=False)  # the key may be revoked meanwhile
    return await conversations.ingest_events(db, source_id, external_chat_id, events, mode, sender)
