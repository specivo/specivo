"""The inbox of client requests: a project's, and those assigned to the reader in every project.

- ``/projects/{key}/conversation-requests/``: ``?tab=`` names one of
  :data:`TABS`, the first is the default; ``client``, ``assignee`` (user ids)
  and ``chat`` (a number) narrow the list and the counts on the tabs.
- ``/my/conversation-requests/``: the same tabs over every project.

A list and its counts hold only requests in chats the reader may open, and a
filter by a client, a person or a chat the reader is not shown answers like
one that does not exist. With the module off, or without
``view_conversations``, the project's page is 404 (``conversation_lookup``).
``frontend/js/modules/request-inbox.js`` reads the page again when a request
changes and puts the changed rows in place.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import client_access, nameable_users, request_pages
from specivo.services.conversation_lookup import find_project
from specivo.services.conversation_urls import requests_url
from specivo.web.conversation_pages_base import chat_rights, nav, render
from specivo.web.deps import ProjectForReader, WebUser
from specivo.web.meeting_form import posted_id
from specivo.web.pagination import LIST_PAGING, Paging
from specivo.web.request_view import RequestView, request_views

if TYPE_CHECKING:
    from collections.abc import Sequence

    from specivo.conversations.schemas.request import RequestOut

router = APIRouter(tags=["web-conversations"], include_in_schema=False)

_lists = conversations.chat_request_list

TABS = ("open", "overdue", "unlinked", "resolved")


@dataclass(frozen=True, slots=True)
class InboxAsk:
    """What the address asks for; an id of 0 is one that cannot exist."""

    tab: str = "open"
    client: int | None = None
    assignee: int | None = None
    chat: int | None = None

    def filters(self) -> conversations.chat_request_list.RequestFilters:
        return _lists.RequestFilters(
            tab=cast("Any", self.tab),
            client_id=self.client,
            assignee_id=self.assignee,
            conversation_number=self.chat,
        )

    @property
    def filtered(self) -> bool:
        return any(value is not None for value in (self.client, self.assignee, self.chat))

    def query(self, **changed: Any) -> str:
        """The address' query with *changed*; what has its default is left out."""
        ask = replace(self, **changed)
        pairs = {
            "tab": ask.tab if ask.tab != TABS[0] else None,
            "client": ask.client,
            "assignee": ask.assignee,
            "chat": ask.chat,
        }
        return urlencode({name: value for name, value in pairs.items() if value is not None})


def _ask(
    tab: str = Query("", max_length=12),
    client: str = Query("", max_length=12),
    assignee: str = Query("", max_length=12),
    chat: str = Query("", max_length=12),
) -> InboxAsk:
    def number(raw: str) -> int | None:
        return (posted_id(raw) or 0) if raw.strip() else None

    return InboxAsk(tab if tab in TABS else TABS[0], number(client), number(assignee), number(chat))


@router.get("/projects/{project_key}/conversation-requests/", response_class=HTMLResponse)
async def project_requests(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    ask: InboxAsk = Depends(_ask),
    paging: Paging = Depends(LIST_PAGING),
) -> Response:
    """The requests of the project's chats the reader may open."""
    await find_project(db, project.key, user, request=request)
    counts = await _lists.counts_for_project(db, project.id, user, ask.filters())
    ask = _existing_tab(ask, counts)
    items, total = await _lists.list_for_project(db, project.id, user, ask.filters(), paging.offset, paging.limit)
    rights = await chat_rights(db, user, project)
    return render(
        request,
        "pages/conversations/requests.html",
        {
            **nav(user, project),
            **_page(requests_url(project.key), ask, counts, paging, total),
            "rights": rights,
            "views": request_views(await request_pages.rows_of(db, items), {project.key: rights}),
            "chips": await _chips(db, user, project, ask),
        },
    )


@router.get("/my/conversation-requests/", response_class=HTMLResponse)
async def own_requests(
    request: Request,
    user: WebUser,
    db: AsyncSession = DB_SESSION,
    ask: InboxAsk = Depends(_ask),
    paging: Paging = Depends(LIST_PAGING),
) -> Response:
    """The requests assigned to the reader, in every chat they may open."""
    counts = await _lists.counts_for_assignee(db, user)
    ask = _existing_tab(InboxAsk(ask.tab), counts)
    items, total = await _lists.list_for_assignee(db, user, ask.filters(), paging.offset, paging.limit)
    return render(
        request,
        "pages/conversations/requests.html",
        {
            "user": user,
            "active_page": "my_requests",
            **_page(requests_url(), ask, counts, paging, total),
            "views": await _across_projects(db, user, items),
        },
    )


def _existing_tab(ask: InboxAsk, counts: conversations.chat_request_list.TabCounts) -> InboxAsk:
    """Without a project that wants an issue for every request there is no list of those without one."""
    return ask if counts.strict or ask.tab != "unlinked" else replace(ask, tab=TABS[0])


def _page(
    url: str, ask: InboxAsk, counts: conversations.chat_request_list.TabCounts, paging: Paging, total: int
) -> dict[str, Any]:
    tabs = [
        {"name": name, "count": getattr(counts, name), "query": ask.query(tab=name)}
        for name in TABS
        if name != "unlinked" or counts.strict
    ]
    return {
        "inbox_url": url,
        "ask": ask,
        "tabs": tabs,
        "none_at_all": not any(tab["count"] for tab in tabs) and not ask.filtered,
        "strict": counts.strict,
        "paging": paging,
        "total": total,
        "filter_query": ask.query(),
        "unfiltered_query": InboxAsk(ask.tab).query(),
    }


async def _across_projects(db: AsyncSession, user: User, items: Sequence[RequestOut]) -> list[RequestView]:
    keys = {item.conversation.project_key for item in items}
    projects = list(await db.scalars(select(Project).where(Project.key.in_(sorted(keys))))) if keys else []
    rights = {project.key: await chat_rights(db, user, project) for project in projects}
    return request_views(await request_pages.rows_of(db, items), rights)


async def _chips(db: AsyncSession, user: User, project: Project, ask: InboxAsk) -> dict[str, dict[str, Any] | None]:
    """The chosen client, person and chat; one the reader is not shown has no name."""

    def chip(name: str, value: int, label: str | None, unknown: str) -> dict[str, Any]:
        query = ask.query(**{name: None})
        url = requests_url(project.key) + (f"?{query}" if query else "")
        return {"value": value, "label": label or unknown, "clear_url": url}

    chips: dict[str, dict[str, Any] | None] = {"client": None, "assignee": None, "chat": None}
    if ask.client is not None:
        known = await client_access.named_to(db, user, project, ask.client)
        chips["client"] = chip("client", ask.client, known.name if known else None, _("Unknown client"))
    if ask.assignee is not None:
        name = await _name_of(db, user, ask.assignee)
        chips["assignee"] = chip("assignee", ask.assignee, name, _("Unknown person"))
    if ask.chat is not None:
        title = await _title_of(db, user, project, ask.chat)
        chips["chat"] = chip("chat", ask.chat, title, _("Unknown chat"))
    return chips


async def _name_of(db: AsyncSession, reader: User, user_id: int) -> str | None:
    person = (await nameable_users.listable_by_viewers(db, reader, {user_id})).get(user_id)
    return (person.display_name or person.login) if person is not None else None


async def _title_of(db: AsyncSession, reader: User, project: Project, number: int) -> str | None:
    try:
        chat = await conversations.find_for_reader(db, reader, project.id, conversations.KIND_CHAT, number)
    except NotFoundError:
        return None
    return chat.title or _("Chat %(number)s") % {"number": chat.number}
