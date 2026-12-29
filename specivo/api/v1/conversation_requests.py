"""Requests API: client messages of chats that wait for staff, and the links from chat messages to items.

A request is found and listed only for who may open its chat; for anyone else
it is 404 and in no total (:mod:`specivo.api.v1.conversations` has the rule).
Marking a message, assigning, dismissing, reopening, linking and removing a
link need ``manage_conversations`` (403). Making an issue needs ``add_issues``
in the issue's project instead. No answer holds words of a chat but the
titles of the chat and the issue.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.request import (
    RequestDismiss,
    RequestMark,
    RequestOut,
    RequestReopen,
    RequestStatus,
    RequestUpdate,
)
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION, READ_DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.chat_request import (
    ChatLinkCreate,
    ChatLinkOut,
    RequestIssueCreate,
    RequestIssueOut,
    RequestLinkCreate,
)
from specivo.schemas.common import PaginatedResponse
from specivo.services import chat_links, chat_request_issues
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.entity_link_types import issue_url
from specivo.services.permission_service import Permission
from specivo.services.provenance import stamp

router = APIRouter(tags=["conversations"])
_requests = conversations.chat_requests
_lists = conversations.chat_request_list

_PROJECT = "/projects/{project_key}"
_REQUEST = f"{_PROJECT}/conversation-requests/{{request_id}}"
_CHAT = f"{_PROJECT}/conversations/chat/{{number}}"
_MAX_INT = 2_147_483_647

RequestId = Annotated[int, Path(gt=0, le=9_223_372_036_854_775_807)]
MessageNumber = Annotated[int, Path(gt=0, le=_MAX_INT)]


def _filters(
    request_status: RequestStatus | None = Query(None, alias="status"),
    overdue: bool = Query(False, description="Only those past their time: no answer, or no issue where one is needed"),
    client: int | None = Query(None, gt=0, le=_MAX_INT, description="A client id: chats held with them"),
    assignee: int | None = Query(None, gt=0, le=_MAX_INT, description="A user id"),
    conversation: int | None = Query(None, gt=0, le=_MAX_INT, description="A chat's number"),
) -> conversations.chat_request_list.RequestFilters:
    return conversations.chat_request_list.RequestFilters(
        status=request_status,
        overdue=overdue,
        client_id=client,
        assignee_id=assignee,
        conversation_number=conversation,
    )


@router.get(f"{_PROJECT}/conversation-requests/", response_model=PaginatedResponse[RequestOut])
async def list_requests(
    project_key: str,
    request: Request,
    filters: conversations.chat_request_list.RequestFilters = Depends(_filters),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[RequestOut]:
    """The requests in the project's chats the caller may open, the one due first at the top."""
    project = await find_project(db, project_key, current_user, request=request)
    items, total = await _lists.list_for_project(db, project.id, current_user, filters, offset, limit)
    return PaginatedResponse[RequestOut](total_count=total, offset=offset, limit=limit, items=items)


@router.get("/users/me/conversation-requests/", response_model=PaginatedResponse[RequestOut])
async def list_own_requests(
    request_status: RequestStatus | None = Query(None, alias="status"),
    overdue: bool = Query(False, description="Only those past their time"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> PaginatedResponse[RequestOut]:
    """The requests assigned to the caller in every project, but those in chats they may no longer open."""
    filters = _lists.RequestFilters(status=request_status, overdue=overdue)
    items, total = await _lists.list_for_assignee(db, current_user, filters, offset, limit)
    return PaginatedResponse[RequestOut](total_count=total, offset=offset, limit=limit, items=items)


@router.patch(f"{_REQUEST}/", response_model=RequestOut)
async def assign_request(
    project_key: str,
    request_id: RequestId,
    data: RequestUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RequestOut:
    """Say who takes care of the request; 422 for somebody who may not open the chat."""
    chat = await _managed(db, project_key, request_id, current_user)
    changed = await _requests.assign(db, chat, request_id, data.assignee_id, data.lock_version, current_user)
    return await _lists.item_out(db, current_user, changed, chat)


@router.post(f"{_REQUEST}/dismiss/", response_model=RequestOut)
async def dismiss_request(
    project_key: str,
    request_id: RequestId,
    data: RequestDismiss,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RequestOut:
    """It needs no answer and no issue; 409 for one that has an issue or was dismissed."""
    chat = await _managed(db, project_key, request_id, current_user)
    changed = await _requests.dismiss(db, chat, request_id, data.reason, data.lock_version, current_user)
    return await _lists.item_out(db, current_user, changed, chat)


@router.post(f"{_REQUEST}/reopen/", response_model=RequestOut)
async def reopen_request(
    project_key: str,
    request_id: RequestId,
    data: RequestReopen,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RequestOut:
    """An answered or dismissed request waits again, from now on; ``linked`` if its messages were linked meanwhile."""
    chat = await _managed(db, project_key, request_id, current_user)
    changed = await _requests.reopen(db, chat, request_id, data.lock_version, current_user)
    await chat_links.settle(db, chat, [changed.first_number], current_user)
    return await _lists.item_out(db, current_user, changed, chat)


@router.post(f"{_REQUEST}/link/", response_model=ChatLinkOut, status_code=status.HTTP_201_CREATED)
async def link_request(
    project_key: str,
    request_id: RequestId,
    data: RequestLinkCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ChatLinkOut:
    """Link the request's first message to an issue, which settles it; 409 when it changed or was dismissed."""
    chat = await _managed(db, project_key, request_id, current_user)
    link = await chat_links.link_request(db, chat, request_id, data.lock_version, data.target, current_user)
    return (await chat_links.links_out(db, [link], current_user))[0]


@router.post(f"{_REQUEST}/issue/", response_model=RequestIssueOut, status_code=status.HTTP_201_CREATED)
async def create_request_issue(
    project_key: str,
    request_id: RequestId,
    data: RequestIssueCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RequestIssueOut:
    """Create an issue from the request, linked ``created_from`` its messages; 403 without ``add_issues``."""
    chat = await chat_request_issues.find_chat_of(db, project_key, request_id, current_user, writes=True)
    made = await chat_request_issues.create_issue(db, chat, request_id, data, current_user)
    changed = await _requests.get(db, chat, request_id)
    return RequestIssueOut(
        issue_id=made.issue.id,
        issue_ref=made.issue.display_key,
        url=issue_url(made.issue.display_key),
        quote_copied=made.copied,
        request=await _lists.item_out(db, current_user, changed, chat),
    )


@router.post(f"{_CHAT}/passages/{{passage_number}}/request/", response_model=RequestOut)
async def mark_message(
    project_key: str,
    number: int,
    passage_number: MessageNumber,
    request: Request,
    data: RequestMark | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RequestOut:
    """Make a message a request that waits from now on; the open request it is in already, if there is one."""
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    version = data.lock_version if data else None
    marked = await _requests.mark(db, chat, passage_number, stamp(current_user).columns(), current_user, version)
    await chat_links.settle(db, chat, [passage_number], current_user)
    return await _lists.item_out(db, current_user, marked, chat)


@router.get(f"{_CHAT}/links/", response_model=list[ChatLinkOut])
async def list_links(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = READ_DB_SESSION,
) -> list[ChatLinkOut]:
    """The issues and pages messages of the chat are linked to, as far as the caller may see them."""
    _project, chat = await find_chat(db, project_key, number, current_user, request=request)
    return await chat_links.list_for_reader(db, chat, current_user)


@router.post(
    f"{_CHAT}/passages/{{passage_number}}/links/", response_model=ChatLinkOut, status_code=status.HTTP_201_CREATED
)
async def link_message(
    project_key: str,
    number: int,
    passage_number: MessageNumber,
    data: ChatLinkCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ChatLinkOut:
    """Link a message, or the messages from it to ``last``, to an issue or a wiki page; its request is ``linked``."""
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    link = await chat_links.link(db, chat, passage_number, data.target, data.last, current_user)
    return (await chat_links.links_out(db, [link], current_user))[0]


@router.delete(f"{_CHAT}/links/{{link_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_messages(
    project_key: str,
    number: int,
    link_id: Annotated[int, Path(gt=0, le=_MAX_INT)],
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove a link; a request left without an issue is answered if it was, else open again."""
    _project, chat = await find_chat(
        db, project_key, number, current_user, Permission.MANAGE_CONVERSATIONS, request=request
    )
    await chat_links.unlink(db, chat, link_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _managed(db: AsyncSession, project_key: str, request_id: int, user: User) -> conversations.Conversation:
    return await chat_request_issues.find_chat_of(db, project_key, request_id, user, Permission.MANAGE_CONVERSATIONS)
