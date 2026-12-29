"""The clients pages: the organisations projects work for, for whoever manages clients in any project.

- ``GET  /clients/``: the clients the reader may see, by name; ``q``,
  ``archived`` and, for administrators, ``without_home`` (clients whose home
  project was deleted: only an administrator can give them another).
- ``GET  /clients/_new/`` and ``POST /clients/``: a new client. (A key never
  holds an underscore, so no client can take that address.)
- ``GET  /clients/_projects/``: the projects the reader may link a client to.
- ``GET  /clients/{key}/``: one client: its projects and its chats, as far as
  the reader may see and open them. Nothing says that there are others.
- ``GET, POST /clients/{key}/edit/``: name and notes.
- ``GET, POST /clients/{key}/projects/``: its projects and its home project.
- ``POST /clients/{key}/archive/``: archive it, or bring it back.

A client the reader may not see is the same 404 as one that does not exist,
and a refused form names no project they may not see. The rules are
``services/client_access``; the logic is ``ClientService``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response

from specivo.core.database import DbSession
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.schemas.client import ClientUpdate
from specivo.services import client_access, client_chats
from specivo.services.client_service import ClientService
from specivo.web.client_forms import ClientForm, form_of, posted, rows_of
from specivo.web.deps import redirect_to, require_user
from specivo.web.meeting_form import posted_id
from specivo.web.page_answers import MAX_SUGGESTIONS, PageRequest, suggestions, text_of
from specivo.web.pagination import LIST_PAGING, Paging

if TYPE_CHECKING:
    from specivo.core.exceptions import AppError
    from specivo.models.client import Client
    from specivo.schemas.client import ClientOut

router = APIRouter(tags=["web-clients"], include_in_schema=False)

CLIENTS = "/clients/"
_NOTICES = frozenset({"created", "saved", "archived", "restored"})
_clients = ClientService()


async def _manager(request: Request, db: DbSession, user: Annotated[User, Depends(require_user)]) -> PageRequest:
    """403 unless the person manages clients somewhere: the rule of every page here."""
    if not await client_access.manages_somewhere(db, user):
        raise PermissionDeniedError(_("You do not have permission to manage clients"))
    return PageRequest(request, db, user)


Manager = Annotated[PageRequest, Depends(_manager)]


async def _render(page: PageRequest, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    return await page.render(
        f"pages/clients/{template}", {"active_page": "clients", "clients_url": CLIENTS, **context}, status_code
    )


async def _out(page: PageRequest, client: Client) -> ClientOut:
    return (await _clients.to_out(page.db, page.user, [client]))[0]


async def _to_change(page: PageRequest, key: str) -> ClientOut:
    """The client, if the reader may change it; 404 or 403 as the service says."""
    client = await _clients.get(page.db, page.user, key)
    await client_access.require_manage_client(page.db, page.user, client)
    return await _out(page, client)


# ---------------------------------------------------------------------------
# The list and a new client
# ---------------------------------------------------------------------------


@router.get(CLIENTS, response_class=HTMLResponse)
async def clients_page(
    page: Manager,
    paging: Annotated[Paging, Depends(LIST_PAGING)],
    q: Annotated[str, Query(max_length=200)] = "",
    archived: bool = False,
    without_home: bool = False,
) -> Response:
    everywhere = client_access.sees_every_client(page.user)
    homeless = without_home and everywhere
    rows, total = await _clients.page(
        page.db, page.user, q, archived, paging.offset, paging.limit, without_home=homeless
    )
    lost = (await _clients.page(page.db, page.user, None, True, 0, 1, without_home=True))[1] if everywhere else 0
    filters = {"q": q, "archived": "true" if archived else "", "without_home": "true" if homeless else ""}
    context = {
        "clients": rows,
        "total": total,
        "paging": paging,
        "query": urlencode({name: value for name, value in filters.items() if value}),
        "q": q,
        "archived": archived,
        "without_home": homeless,
        "lost_homes": lost,
    }
    return await _render(page, "list.html", context)


async def _rows(page: PageRequest, form: ClientForm) -> list[dict[str, Any]]:
    return rows_of(form, await client_access.names_shown(page.db, page.user, form.projects))


async def _new_page(page: PageRequest, form: ClientForm, status_code: int = 200) -> Response:
    return await _render(page, "new.html", {"form": form, "chosen": await _rows(page, form)}, status_code)


@router.get(CLIENTS + "_new/", response_class=HTMLResponse)
async def new_client_page(page: Manager) -> Response:
    return await _new_page(page, ClientForm())


@router.get(CLIENTS + "_projects/", response_model=None)
async def suggest_client_projects(
    page: Manager,
    q: Annotated[str, Query(max_length=100)] = "",
    offset: Annotated[int, Query(ge=0, le=10_000)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_SUGGESTIONS)] = 20,
) -> Response:
    """The projects in which the reader may manage clients."""
    found = await client_access.projects_to_pick(page.db, page.user, q, offset, limit)
    return suggestions((project.key, project.name, project.key) for project in found)


@router.post(CLIENTS, response_model=None)
async def create_client(page: Manager) -> Response:
    form = posted(await page.request.form())
    data = form.new_client()
    if data is not None:
        client = await page.attempt(lambda: _clients.create(page.db, data, page.user), form.refuse)
        if client is not None:
            return redirect_to(f"{CLIENTS}{client.key}/?notice=created", 303)
    return await _new_page(page, form, 422)


# ---------------------------------------------------------------------------
# One client
# ---------------------------------------------------------------------------


async def _client_page(
    page: PageRequest, key: str, paging: Paging, notice: str = "", problem: str = "", status_code: int = 200
) -> Response:
    client = await _clients.get(page.db, page.user, key)
    chats, total = await client_chats.page(page.db, client, page.user, paging.offset, paging.limit)
    context = {
        "client": await _out(page, client),
        "chats": chats,
        "total": total,
        "paging": paging,
        "notice": notice if notice in _NOTICES else "",
        "problem": problem,
    }
    return await _render(page, "client.html", context, status_code)


@router.get(CLIENTS + "{key}/", response_class=HTMLResponse)
async def client_page(
    key: str,
    page: Manager,
    paging: Annotated[Paging, Depends(LIST_PAGING)],
    notice: Annotated[str, Query(max_length=20)] = "",
) -> Response:
    return await _client_page(page, key, paging, notice)


@router.get(CLIENTS + "{key}/edit/", response_class=HTMLResponse)
async def edit_client_page(key: str, page: Manager) -> Response:
    client = await _to_change(page, key)
    return await _render(page, "edit.html", {"client": client, "form": form_of(client)})


@router.post(CLIENTS + "{key}/edit/", response_model=None)
async def update_client(key: str, page: Manager) -> Response:
    client = await _to_change(page, key)
    form = posted(await page.request.form())
    data = form.details()
    if data is not None:
        saved = await page.attempt(lambda: _clients.update(page.db, key, data, page.user), form.refuse)
        if saved is not None:
            return redirect_to(f"{CLIENTS}{saved.key}/?notice=saved", 303)
    return await _render(page, "edit.html", {"client": client, "form": form}, 422)


@router.get(CLIENTS + "{key}/projects/", response_class=HTMLResponse)
async def client_projects_page(key: str, page: Manager) -> Response:
    client = await _to_change(page, key)
    form = form_of(client)
    return await _render(page, "projects.html", {"client": client, "form": form, "chosen": await _rows(page, form)})


@router.post(CLIENTS + "{key}/projects/", response_model=None)
async def update_client_projects(key: str, page: Manager) -> Response:
    """The projects, with the dedicated ones, and the home project."""
    client = await _to_change(page, key)
    form = posted(await page.request.form())
    data = form.links()
    if data is not None:
        home = form.home_project or None
        saved = await page.attempt(lambda: _clients.save_projects(page.db, key, data, home, page.user), form.refuse)
        if saved is not None:
            return redirect_to(f"{CLIENTS}{saved.key}/?notice=saved", 303)
    context = {"client": client, "form": form, "chosen": await _rows(page, form)}
    return await _render(page, "projects.html", context, 422)


@router.post(CLIENTS + "{key}/archive/", response_model=None)
async def archive_client(key: str, page: Manager) -> Response:
    """Archive the client, or bring it back."""
    await _to_change(page, key)
    data = await page.request.form()
    archived = data.get("archived") == "1"
    change = ClientUpdate(lock_version=posted_id(text_of(data, "lock_version", 20)) or 0, archived=archived)
    refusals: list[AppError] = []
    saved = await page.attempt(lambda: _clients.update(page.db, key, change, page.user), refusals.append)
    if saved is None:
        first = Paging(per_page=25)
        return await _client_page(page, key, first, problem=refusals[0].message, status_code=refusals[0].status_code)
    return redirect_to(f"{CLIENTS}{saved.key}/?notice={'archived' if archived else 'restored'}", 303)
