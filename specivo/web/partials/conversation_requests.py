"""Fragments and suggestions of the pages that show client requests: the inbox and the page of a chat.

- ``GET .../conversation-requests/{id}/dialog/{kind}/``: the dialog of one of
  ``request_view.DIALOGS``, filled for this request. Its form is sent to the
  REST routes (``frontend/js/modules/request-actions.js``), which check
  everything again.
- ``GET .../conversation-requests/{id}/assignees/``: who can take care of it.
- ``GET .../conversations/chat/{n}/requests/``: what the page of a chat shows
  of its requests: the ones that wait and the suggestions, read anew after a change.
- ``GET .../conversation-requests/chats/``: the chats of the inbox' filter.

A request in a chat the reader may not open is 404, like one that does not exist.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.services import chat_request_issues, request_pages, request_suggested_issues
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.permission_service import Permission
from specivo.web.conversation_context import OpenChat
from specivo.web.conversation_pages_base import HEADERS, SearchWords, render
from specivo.web.deps import ProjectForReader, WebUser
from specivo.web.request_view import DIALOGS, request_views

router = APIRouter(tags=["web-conversations"], include_in_schema=False)

_PROJECT = "/projects/{project_key}"
_REQUEST = f"{_PROJECT}/conversation-requests/{{request_id}}"
_chats = conversations.ConversationService()

RequestId = Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)]
Offset = Annotated[int, Query(ge=0, le=500)]
Limit = Annotated[int, Query(ge=1, le=50)]


@router.get(f"{_PROJECT}/conversation-requests/chats/", response_model=None)
async def chat_choices(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: SearchWords = "",
    offset: Offset = 0,
    limit: Limit = 20,
) -> Response:
    """The project's chats the reader may open: ``[{id, name, note}]``, the id being the chat's number."""
    await find_project(db, project.key, user, request=request)
    filters = conversations.ConversationFilters(q=q or None)
    chats, _total = await _chats.list_for_reader(db, project.id, user, filters, offset, limit)
    items = await _chats.items_out(db, project.key, chats, user)
    return _json(
        [
            {
                "id": chat.number,
                "name": chat.title or _("Chat %(number)s") % {"number": chat.number},
                "note": chat.client.name if chat.client else "",
            }
            for chat in items
        ]
    )


@router.get(f"{_REQUEST}/assignees/", response_model=None)
async def assignee_choices(
    request_id: RequestId,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    q: SearchWords = "",
    offset: Offset = 0,
    limit: Limit = 20,
) -> Response:
    """Who may open the request's chat, of those the reader may name: ``[{id, name, note}]``."""
    chat = await chat_request_issues.find_chat_of(db, project.key, request_id, user, Permission.MANAGE_CONVERSATIONS)
    people = await request_pages.assignee_choices(db, chat, user, q, offset, limit)
    return _json([{"id": u.id, "name": u.display_name or u.login, "note": u.login} for u in people])


@router.get(f"{_REQUEST}/dialog/{{kind}}/", response_class=HTMLResponse)
async def request_dialog(
    request: Request,
    request_id: RequestId,
    kind: str,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The dialog; 409 when the request is no longer in a state for it, 403 without the right."""
    chat = await chat_request_issues.find_chat_of(db, project.key, request_id, user)
    page = OpenChat(request, db, user, project, chat)
    if kind not in DIALOGS:
        raise NotFoundError()
    rights = await page.rights()
    if not (rights.add_issues if kind == "issue" else rights.manage):
        raise PermissionDeniedError(_("You do not have permission to do this"))
    found = await request_pages.read_request(db, chat, request_id, user)
    [view] = request_views(await request_pages.rows_of(db, [found.request]), {project.key: rights})
    if kind not in view.actions:
        raise ConflictError(_("The request was changed meanwhile."))
    context: dict[str, Any] = {
        "project": project,
        "user": user,
        "kind": kind,
        "view": view,
        "messages": found.messages,
        "more_messages": found.more,
        "reason_max": conversations.REQUEST_REASON_MAX,
    }
    if kind == "issue":
        context |= await page.issue_choices(rights)
    elif kind == "link":
        context["suggested"] = await request_suggested_issues.suggested_issues(db, chat, request_id, user)
    return render(request, "pages/conversations/_request_dialog.html", context)


@router.get(f"{_PROJECT}/conversations/chat/{{number}}/requests/", response_class=HTMLResponse)
async def chat_requests(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """The chat's waiting requests and the suggestions, as its page shows them."""
    project, chat = await find_chat(db, project.key, number, user, request=request)
    page = OpenChat(request, db, user, project, chat)
    context = await page.base_context()
    rights = context["rights"]
    context |= {**await page.waiting(rights), **await page.suggested(rights)}
    return render(request, "pages/conversations/_chat_requests.html", context)


def _json(rows: list[dict[str, Any]]) -> Response:
    return JSONResponse(rows, headers=HEADERS)
