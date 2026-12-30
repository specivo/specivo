"""Clients API: the organisations projects work for.

``/clients/`` spans projects: the caller sees the clients of the projects whose
issues they may view, and of each client only those projects. ``GET
/projects/{key}/clients/`` lists one project's, for pickers. A client or project
out of reach is 404.

Changes need ``manage_clients`` (403) in the client's home project, and a new
link or home also in that project. See ``specivo.services.client_access``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.client import ClientCreate, ClientOut, ClientProjectsReplace, ClientUpdate, ProjectClientOut
from specivo.schemas.common import PaginatedResponse
from specivo.services import client_access
from specivo.services.client_service import ClientService

router = APIRouter(tags=["clients"])
_clients = ClientService()

Caller = Annotated[User, Depends(get_current_user)]
Search = Annotated[str | None, Query(max_length=200, description="Part of the name, any case")]
Archived = Annotated[bool, Query(description="Archived clients too")]
Homeless = Annotated[bool, Query(description="Only clients whose home project was deleted, archived ones too")]
Offset = Annotated[int, Query(ge=0)]
Limit = Annotated[int, Query(ge=1, le=MAX_PAGE_LIMIT)]


@router.get("/clients/", response_model=PaginatedResponse[ClientOut])
async def list_clients(
    caller: Caller,
    q: Search = None,
    archived: Archived = False,
    without_home: Homeless = False,
    offset: Offset = 0,
    limit: Limit = DEFAULT_PAGE_LIMIT,
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[ClientOut]:
    """The clients of every project whose issues the caller may view, by name."""
    items, total = await _clients.page(db, caller, q, archived, offset, limit, without_home=without_home)
    return PaginatedResponse[ClientOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post("/clients/", response_model=ClientOut, status_code=status.HTTP_201_CREATED)
async def create_client(data: ClientCreate, caller: Caller, db: AsyncSession = DB_SESSION) -> ClientOut:
    """A new client of at least one project, in each of which the caller may manage clients."""
    client = await _clients.create(db, data, caller)
    return (await _clients.to_out(db, caller, [client]))[0]


@router.get("/clients/{client_key}/", response_model=ClientOut)
async def get_client(client_key: str, caller: Caller, db: AsyncSession = DB_SESSION) -> ClientOut:
    client = await _clients.get(db, caller, client_key)
    return (await _clients.to_out(db, caller, [client]))[0]


@router.patch("/clients/{client_key}/", response_model=ClientOut)
async def update_client(
    client_key: str, data: ClientUpdate, caller: Caller, db: AsyncSession = DB_SESSION
) -> ClientOut:
    """Change the name, the notes or the home project, or archive the client (``archived: true``) and bring it back."""
    client = await _clients.update(db, client_key, data, caller)
    return (await _clients.to_out(db, caller, [client]))[0]


@router.put("/clients/{client_key}/projects/", response_model=ClientOut)
async def replace_client_projects(
    client_key: str, data: ClientProjectsReplace, caller: Caller, db: AsyncSession = DB_SESSION
) -> ClientOut:
    """Link the client to exactly these projects, besides those the caller cannot see; its home project stays."""
    client = await _clients.replace_projects(db, client_key, data, caller)
    return (await _clients.to_out(db, caller, [client]))[0]


@router.get("/projects/{project_key}/clients/", response_model=PaginatedResponse[ProjectClientOut])
async def list_project_clients(
    project_key: str,
    caller: Caller,
    q: Search = None,
    archived: Archived = False,
    offset: Offset = 0,
    limit: Limit = DEFAULT_PAGE_LIMIT,
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[ProjectClientOut]:
    """The project's clients, by name; needs ``view_issues``."""
    project = await client_access.project_for_reader(db, caller, project_key)
    items, total = await _clients.clients_of(db, project, caller, q, archived, offset, limit)
    return PaginatedResponse[ProjectClientOut](total_count=total, offset=offset, limit=limit, items=items)
