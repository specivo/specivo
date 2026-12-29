"""Fragments and suggestions of the pages of a project's chats (``web.pages.conversations``).

- ``GET .../chat/{n}/messages/``: a window of messages as list items: ``before``
  or ``after`` a message, by ``thread`` and words (``q``); or just the messages
  of ``numbers`` (comma separated, at most 20), which the page redraws after an
  action.
- ``POST .../chat/{n}/people/{id}/``: say who a speaker is; answers their row
  and names them to the page (``HX-Trigger: sp:chat-speaker``), which relabels
  their messages.
- ``POST .../conversations/connect/``: a new connect code; ``GET .../connect/{id}/``
  what became of it, asked every few seconds while the dialog shows it.
- ``.../people/choices/``, ``.../members/choices/`` and ``.../conversations/clients/``:
  the suggestions of the search fields, as JSON.

Access is that of the pages. A code is shown to the person who made it, once.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.source import ConnectCodeCreate
from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.rate_limit import rate_limit
from specivo.services import chat_pages
from specivo.services.client_service import ClientService
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.conversation_urls import chat_url
from specivo.services.permission_service import Permission
from specivo.web.conversation_context import MessagesAsk, OpenChat
from specivo.web.conversation_pages_base import HEADERS, SearchWords, render
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.meeting_form import posted_id

router = APIRouter(tags=["web-conversations"], include_in_schema=False)

_PROJECT = "/projects/{project_key}/conversations"
_CHAT = f"{_PROJECT}/chat/{{number}}"
_MAX_BIGINT = 9_223_372_036_854_775_807

_clients = ClientService()

Offset = Annotated[int, Query(ge=0, le=500)]
Limit = Annotated[int, Query(ge=1, le=50)]


def _numbers(raw: str) -> tuple[int, ...]:
    """The message numbers of ``numbers=3,17``; 422 for anything else."""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if len(parts) > chat_pages.REDRAW_LIMIT or not all(
        part.isascii() and part.isdigit() and 0 < int(part) <= MAX_DB_INT for part in parts
    ):
        raise ValidationError(f"numbers: at most {chat_pages.REDRAW_LIMIT} message numbers, separated by commas")
    return tuple(int(part) for part in parts)


def _window(
    before: int | None = Query(None, ge=1, le=MAX_DB_INT),
    after: int | None = Query(None, ge=1, le=MAX_DB_INT),
    thread: int | None = Query(None, ge=1, le=_MAX_BIGINT),
    q: SearchWords = "",
    numbers: str = Query("", max_length=400),
) -> MessagesAsk:
    return MessagesAsk(before=before, after=after, thread=thread, q=q, numbers=_numbers(numbers))


@router.get(f"{_CHAT}/messages/", response_class=HTMLResponse)
async def messages_partial(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    ask: MessagesAsk = Depends(_window),
) -> Response:
    """A window of the chat's messages (see the module docstring)."""
    project, chat = await find_chat(db, project.key, number, user, request=request)
    page = OpenChat(request, db, user, project, chat)
    context = {**await page.base_context(), **await page.messages(ask)}
    context |= await page.waiting(context["rights"], context["rows"])
    if context["lost"] is not None:
        context |= {"rows": [], "older_query": "", "newer_query": "", "gone_beside": True}
    # It goes beside the messages that are there already, so it leads on in its own direction only.
    if ask.before is not None:
        context["newer_query"] = ""
    elif ask.after is not None:
        context["older_query"] = ""
    return render(request, "pages/conversations/_messages.html", context)


# ---------------------------------------------------------------------------
# People and members
# ---------------------------------------------------------------------------


@router.post(f"{_CHAT}/people/{{speaker_id}}/", response_model=None)
async def map_person(
    request: Request,
    number: int,
    speaker_id: Annotated[int, Path(ge=1, le=_MAX_BIGINT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    target: str = Form("", max_length=300),
) -> Response:
    """Say who the speaker is with the form's ``target`` (a token of the suggestions); answers the row."""
    project, chat = await find_chat(db, project.key, number, user, Permission.MANAGE_CONVERSATIONS, request=request)
    page = OpenChat(request, db, user, project, chat)
    htmx = bool(request.headers.get("hx-request"))
    error = ""
    try:
        async with db.begin_nested():
            person = await chat_pages.map_person(db, chat, speaker_id, target, user)
    except AppError as exc:
        if not htmx or exc.status_code not in (409, 422):
            raise  # a plain form gets the usual error page rather than a silent redirect
        error = exc.message
        await db.refresh(chat)
        person = await conversations.chat_people.get_person(db, chat, speaker_id, user)
    if not htmx:
        return redirect_to(f"{chat_url(project.key, chat.number)}?tab=people", 303)
    context = {**await page.base_context(), "person": person, "error": error, "saved": not error}
    response = render(request, "pages/conversations/_person.html", context)
    if not error:
        response.headers["HX-Trigger"] = json.dumps({"sp:chat-speaker": {"id": person.id, "name": person.name}})
    return response


@router.get(f"{_CHAT}/people/choices/", response_model=None)
async def people_choices(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: SearchWords = "",
    offset: Offset = 0,
    limit: Limit = 20,
) -> Response:
    """Who a speaker may be: ``[{value, label, group}]``."""
    project, _chat = await find_chat(db, project.key, number, user, Permission.MANAGE_CONVERSATIONS, request=request)
    choices = await chat_pages.people_choices(db, project, user, q, offset, limit)
    return _json([{"value": c.value, "label": c.label, "group": c.group} for c in choices])


@router.get(f"{_CHAT}/members/choices/", response_model=None)
async def member_choices(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: SearchWords = "",
    offset: Offset = 0,
    limit: Limit = 20,
) -> Response:
    """People of the project who are no members of the chat yet: ``[{id, name, note}]``."""
    project, chat = await find_chat(db, project.key, number, user, Permission.MANAGE_CONVERSATIONS, request=request)
    people = await chat_pages.member_choices(db, project, chat, q, offset, limit)
    return _json([{"id": u.id, "name": u.display_name or u.login, "note": u.login} for u in people])


def _json(rows: list[dict[str, Any]]) -> Response:
    return JSONResponse(rows, headers=HEADERS)


# ---------------------------------------------------------------------------
# The list: clients, and connecting a chat
# ---------------------------------------------------------------------------


@router.get(f"{_PROJECT}/clients/", response_model=None)
async def client_choices(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: SearchWords = "",
    offset: Offset = 0,
    limit: Limit = 20,
) -> Response:
    """The project's clients the reader may see: ``[{id, name, note}]``."""
    project = await find_project(db, project.key, user, request=request)
    clients, _total = await _clients.clients_of(db, project, user, q.strip() or None, offset=offset, limit=limit)
    return _json([{"id": c.id, "name": c.name, "note": c.key} for c in clients])


@router.post(f"{_PROJECT}/connect/", response_model=None)
async def connect_code(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    access: str = Form("members", max_length=12),
    client_id: str = Form("", max_length=12),
    _rl: None = Depends(rate_limit("chat_connect_code", max_requests=10, window_seconds=60)),
) -> Response:
    """Make a connect code and show it, this once."""
    project = await find_project(db, project.key, user, Permission.MANAGE_CONVERSATIONS, request=request)
    data = ConnectCodeCreate(
        access="project" if access == "project" else "members", client_id=posted_id(client_id.strip())
    )
    context: dict[str, Any] = {"project": project, "user": user}
    try:
        async with db.begin_nested():
            context["code"] = await conversations.create_connect_code(db, project.id, data, user)
    except AppError as exc:
        if exc.status_code == 404:
            raise
        return render(request, "pages/conversations/_connect_code.html", {**context, "error": exc.message})
    context["sources"] = await chat_pages.connectable_sources(db, project)
    return render(request, "pages/conversations/_connect_code.html", context)


@router.get(f"{_PROJECT}/connect/{{code_id}}/", response_model=None)
async def connect_state(
    request: Request,
    code_id: Annotated[int, Path(ge=1, le=_MAX_BIGINT)],
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """What became of the reader's code: 204 while it waits, else what the dialog shows in its place."""
    project = await find_project(db, project.key, user, Permission.MANAGE_CONVERSATIONS, request=request)
    found = await conversations.connect_code_state(db, project.id, code_id, user)
    if found is None:
        raise NotFoundError()
    if found.state == "waiting":
        return Response(status_code=204, headers=HEADERS)
    context: dict[str, Any] = {"project": project, "user": user, "state": found.state}
    if found.chat is not None:
        context |= {"chat_title": found.chat.title, "chat_url": chat_url(project.key, found.chat.number)}
    return render(request, "pages/conversations/_connect_state.html", context)
