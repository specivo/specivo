"""Pages of a project's chats: the list, and one chat with its messages, people, members, history and settings.

- ``/projects/{key}/conversations/``: the chats the reader may open, latest
  activity first, and "Connect a chat" (``web.partials.conversations``).
- ``/projects/{key}/conversations/chat/{n}/``: the chat. ``?tab=`` names one
  of :data:`TABS`; the first, the messages, is the default. It shows the last
  messages, ``?before=N`` those before message N, ``?after=N`` those after,
  ``?at=N`` those around it, ``?thread=ID`` one thread and ``?q=`` the
  messages with these words: plain links, so everything can be read without
  JavaScript, which loads the same windows as the reader scrolls
  (``frontend/js/modules/conversation.js``). ``#p34`` is message 34
  (``services.conversation_urls`` writes all of these addresses).
- ``POST .../settings/``, ``.../legal-hold/`` and ``.../members/``: plain
  forms; a refused one comes back with what was typed. A shorter time to keep
  messages is saved only after a step that says how many messages go.

Access is that of the REST routes (``services.conversation_lookup``): with
the module off, without ``view_conversations``, or for a chat the reader may
not open, every page is 404, and such a chat is not in the list nor in its
total. A write without its permission is 403.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast, get_args
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.conversation import ConversationStatus, MemberIn
from specivo.core.constants import MAX_DB_INT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.services import chat_pages, chat_quote_copies, client_access
from specivo.services.conversation_lookup import find_chat, find_project
from specivo.services.conversation_urls import chat_url, list_url
from specivo.services.meeting_history import history_rows
from specivo.services.permission_service import Permission, check_permission
from specivo.web.conversation_context import MessagesAsk, OpenChat
from specivo.web.conversation_form import (
    SettingsForm,
    read_settings,
    refusal,
    settings_of,
    settings_update,
    text_of,
)
from specivo.web.conversation_pages_base import SearchWords, chat_rights, nav, render
from specivo.web.conversation_view import source_label
from specivo.web.deps import ProjectForReader, WebUser, redirect_to
from specivo.web.history_import_view import import_problem
from specivo.web.meeting_form import posted_id
from specivo.web.pagination import LIST_PAGING, Paging
from specivo.web.project_navigation import load_navigation_for_answer

if TYPE_CHECKING:
    from specivo.conversations.schemas.conversation import ConversationOut
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-conversations"], include_in_schema=False)

#: The tabs of a chat, in order; the first is the default.
TABS = ("messages", "people", "members", "history", "settings")
STATUSES: tuple[str, ...] = get_args(ConversationStatus)
HISTORY_PAGE = 50
_MAX_BIGINT = 9_223_372_036_854_775_807
_NOTICES = frozenset({"saved", "held", "released", "member_added", "member_removed", "member_changed"})
_CHAT = "/projects/{project_key}/conversations/chat/{number}"

_chats = conversations.ConversationService()
_revisions = conversations.RevisionReader()


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _list_filters(
    q: SearchWords = "",
    status: str = Query("", max_length=12),
    client: str = Query("", max_length=12),
) -> conversations.ConversationFilters:
    return conversations.ConversationFilters(
        q=q or None,
        status=status if status in STATUSES else None,
        client_id=(posted_id(client) or 0) if client.strip() else None,
    )


async def _client_chip(
    db: AsyncSession, user: User, project: Project, client_id: int | None, kept: str
) -> dict[str, Any] | None:
    if client_id is None:
        return None
    known = await client_access.named_to(db, user, project, client_id)
    return {
        "value": client_id,
        "label": known.name if known is not None else _("Unknown client"),
        "clear_url": list_url(project.key) + (f"?{kept}" if kept else ""),
    }


def _list_query(filters: conversations.ConversationFilters, *, client: bool = True) -> str:
    pairs = [("q", filters.q), ("status", filters.status)]
    if client:
        pairs.append(("client", str(filters.client_id) if filters.client_id is not None else None))
    return urlencode([(name, value) for name, value in pairs if value])


@router.get("/projects/{project_key}/conversations/", response_class=HTMLResponse)
async def conversation_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    paging: Paging = Depends(LIST_PAGING),
    filters: conversations.ConversationFilters = Depends(_list_filters),
) -> Response:
    """The project's chats the reader may open, latest activity first."""
    await find_project(db, project.key, user, request=request)
    rows, total = await chat_pages.list_rows(db, project, user, filters, paging.offset, paging.limit)
    rights = await chat_rights(db, user, project)
    query = _list_query(filters)
    return render(
        request,
        "pages/conversations/list.html",
        {
            **nav(user, project),
            "list_url": list_url(project.key),
            "rows": rows,
            "total": total,
            "paging": paging,
            "filters": filters,
            "filter_query": query,
            "filtered": bool(query),
            "client_chip": await _client_chip(db, user, project, filters.client_id, _list_query(filters, client=False)),
            "statuses": STATUSES,
            "rights": rights,
            "source_label": source_label,
            "sources": await chat_pages.connectable_sources(db, project) if rights.manage else [],
        },
    )


# ---------------------------------------------------------------------------
# One chat
# ---------------------------------------------------------------------------


def _messages_ask(
    before: int | None = Query(None, ge=1, le=MAX_DB_INT),
    after: int | None = Query(None, ge=1, le=MAX_DB_INT),
    at: int | None = Query(None, ge=1, le=MAX_DB_INT),
    thread: int | None = Query(None, ge=1, le=_MAX_BIGINT),
    q: SearchWords = "",
) -> MessagesAsk:
    return MessagesAsk(before=before, after=after, at=at, thread=thread, q=q)


async def _history(page: OpenChat, message: int | None, paging: Paging) -> dict[str, Any]:
    revisions, total = await _revisions.list_for_reader(
        page.db,
        page.chat,
        page.user,
        passage=message,
        offset=paging.offset,
        limit=paging.limit,
        newest_first=True,
    )
    hidden = await conversations.chat_facts.hidden_words(page.db, page.chat, page.user, {r.id for r in revisions})
    rows = [
        replace(row, extra_text=hidden.get(revision.id, row.extra_text))
        for row, revision in zip(history_rows(revisions, _("Someone")), revisions, strict=True)
    ]
    numbers = {row.passage_number for row in rows if row.passage_number is not None}
    from_file = await conversations.file_messages.numbers_of(page.db, page.chat, numbers)
    return {"revisions": rows, "revisions_total": total, "history_message": message, "from_file": from_file}


async def _settings(
    page: OpenChat, out: ConversationOut, form: SettingsForm | None, preview: Any = None
) -> dict[str, Any]:
    form = form or settings_of(out)
    client_id = posted_id(form.client_id)
    client = None
    if client_id is not None:
        client = await client_access.choosable(page.db, page.user, page.project.id, client_id, page.chat.client_id)
    brought = out.history_import
    return {
        "form": form,
        "import_problem": import_problem(brought.state, brought.error) if brought is not None else "",
        "client_choice": {"id": client.id, "name": client.name, "note": ""} if client is not None else None,
        "max_days": conversations.retention.longest_days(),
        "preview": preview,
    }


async def _tab(page: OpenChat, tab: str, ask: MessagesAsk, message: int | None, paging: Paging) -> dict[str, Any]:
    """What the open tab reads."""
    if tab == "people":
        return await page.people(paging.offset, chat_pages.PEOPLE_PAGE)
    if tab == "history":
        return await _history(page, message, paging)
    if tab != "messages":
        return {}
    rights = await page.rights()
    copies = await chat_quote_copies.copies_of_hidden(page.db, page.chat, page.user) if rights.manage else None
    messages = await page.messages(ask)
    return {
        **messages,
        **await page.people(0, chat_pages.PEOPLE_PANEL),
        **await page.issue_choices(rights),
        **await page.waiting(rights, [row.message.number for row in messages["rows"]]),
        **await page.suggested(rights),
        "quote_copies": copies,
    }


async def _show(
    page: OpenChat,
    tab: str,
    more: dict[str, Any] | None = None,
    *,
    errors: dict[str, str] | None = None,
    form: SettingsForm | None = None,
    preview: Any = None,
    status_code: int = 200,
) -> Response:
    """The page with *tab* open; *more* is what the tab shows."""
    if page.request.method == "POST":
        await load_navigation_for_answer(page.request, page.db, page.user, page.project)
    context = {**await page.base_context(), **await page.facts(), **(more or {})}
    if tab == "settings":
        context |= await _settings(page, context["out"], form, preview)
    shown = [name for name in TABS if name != "settings" or context["rights"].settings]
    return render(
        page.request,
        "pages/conversations/detail.html",
        {**context, "tabs": shown, "tab": tab, "errors": errors or {}},
        status_code=status_code,
    )


@router.get(f"{_CHAT}/", response_class=HTMLResponse)
async def chat_page(
    request: Request,
    number: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    tab: str = Query("messages", max_length=12),
    ask: MessagesAsk = Depends(_messages_ask),
    message: int | None = Query(None, ge=1, le=MAX_DB_INT),
    paging: Paging = Depends(LIST_PAGING),
    notice: str = Query("", max_length=20),
) -> Response:
    """The chat with one of its tabs; see the module docstring."""
    project, chat = await find_chat(db, project.key, number, user, request=request)
    page = OpenChat(request, db, user, project, chat)
    if tab not in TABS or (tab == "settings" and not (await page.rights()).settings):
        tab = TABS[0]
    size = {"people": chat_pages.PEOPLE_PAGE, "history": HISTORY_PAGE}.get(tab)
    if size is not None:
        paging = Paging(page=paging.page, per_page=size, default_per_page=size, sizes=(size,))
    more = await _tab(page, tab, ask, message, paging)
    return await _show(page, tab, {**more, "paging": paging, "notice": notice if notice in _NOTICES else ""})


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------


async def _open_for(
    request: Request, db: AsyncSession, user: User, project: Project, number: int, permission: Permission
) -> OpenChat:
    project, chat = await find_chat(db, project.key, number, user, permission, request=request)
    return OpenChat(request, db, user, project, chat)


async def _save(page: OpenChat, write: Callable[[], Awaitable[object]]) -> tuple[dict[str, str], int]:
    """Run *write* in a savepoint; what a refusal says by field, with its status. A 404 goes on as it is."""
    try:
        async with page.db.begin_nested():
            await write()
    except AppError as exc:
        if exc.status_code == 404:
            raise
        await page.db.refresh(page.chat)  # the rolled back savepoint expired it
        return refusal(exc), exc.status_code
    return {}, 200


async def _done(page: OpenChat, tab: str, notice: str) -> Response:
    """Back to the tab; to the list when the reader has just shut themselves out of the chat."""
    await page.db.refresh(page.chat)
    if not await conversations.is_conversation_visible(page.db, page.chat, page.user):
        return redirect_to(list_url(page.project.key), 303)
    return redirect_to(f"{chat_url(page.project.key, page.chat.number)}?tab={tab}&notice={notice}", 303)


async def _expires(page: OpenChat, form: SettingsForm, days: int | None) -> Any:
    """What a new number of days would delete, while the person has not confirmed it; None: nothing to ask."""
    current = page.chat.conversation_retention_days
    shorter = days is not None and (current is None or days < current)
    if not shorter or posted_id(form.confirmed_days) == days:
        return None
    if not await check_permission(page.user, page.project.id, Permission.DELETE_CONVERSATIONS, page.db, page.request):
        return None  # the save refuses it
    preview = await conversations.retention.preview_days(page.db, page.chat, days)
    return preview if preview.messages else None


@router.post(f"{_CHAT}/settings/", response_model=None)
async def save_settings(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Save the settings form; a time that deletes messages comes back once with how many, to be confirmed."""
    page = await _open_for(request, db, user, project, number, Permission.MANAGE_CONVERSATIONS)
    form = read_settings(await request.form())
    out = await _chats.to_out(db, page.project.key, page.chat, user)
    data, errors = settings_update(form, out)
    if data is None:
        return await _show(page, "settings", errors=errors, form=form, status_code=422)
    if "conversation_retention_days" in data.model_fields_set:
        preview = await _expires(page, form, data.conversation_retention_days)
        if preview is not None:
            return await _show(page, "settings", form=form, preview=preview)
    errors, status = await _save(page, lambda: _chats.update(db, page.chat, data, user))
    if errors:
        return await _show(page, "settings", errors=errors, form=form, status_code=status)
    return await _done(page, "settings", "saved")


@router.post(f"{_CHAT}/legal-hold/", response_model=None)
async def save_legal_hold(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Set or lift the legal hold; needs ``manage_project``."""
    page = await _open_for(request, db, user, project, number, Permission.MANAGE_PROJECT)
    held = text_of(await request.form(), "held") == "1"
    errors, status = await _save(page, lambda: conversations.set_legal_hold(db, page.chat, user, held=held))
    if errors:
        return await _show(page, "settings", errors={"hold": next(iter(errors.values()))}, status_code=status)
    return await _done(page, "settings", "held" if held else "released")


@router.post(f"{_CHAT}/members/", response_model=None)
async def change_members(
    request: Request, number: int, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION
) -> Response:
    """Add or remove one member, or change their role."""
    page = await _open_for(request, db, user, project, number, Permission.MANAGE_CONVERSATIONS)
    posted = await request.form()
    op, user_id = text_of(posted, "op"), posted_id(text_of(posted, "user_id"))
    if op not in get_args(chat_pages.MemberOp.__value__) or user_id is None:
        errors = {"user_id": _("Choose a person from the list.")}
        return await _show(page, "members", errors=errors, status_code=422)
    role = "owner" if text_of(posted, "role") == "owner" else "member"
    out = await _chats.to_out(db, page.project.key, page.chat, user)
    wanted, version = MemberIn(user_id=user_id, role=cast("Any", role)), posted_id(text_of(posted, "lock_version"))
    change = cast("chat_pages.MemberOp", op)

    async def write() -> None:
        await chat_pages.change_member(db, page.chat, out.members, change, wanted, version or 0, user)

    errors, status = await _save(page, write)
    if errors:
        chosen = await chat_pages.member_choice(db, page.project, user_id) if op == "add" else None
        return await _show(
            page, "members", {"member_choice": chosen, "member_role": role}, errors=errors, status_code=status
        )
    return await _done(page, "members", {"add": "member_added", "remove": "member_removed"}.get(op, "member_changed"))
