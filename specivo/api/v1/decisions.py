"""Decision log API: a project's decisions, superseding them, and their links to issues and pages.

All routes are under ``/projects/{key}/decisions/`` and address a decision by
its number. Reading needs ``view_issues`` or ``view_wiki`` in the project; a
project the caller cannot read answers 404 exactly like a missing one, for
every route. Writes need ``manage_decisions`` (403 without it); an agent
acting for a person also needs the person to hold it and to see every item
the write names (403 ``on_behalf_of_not_permitted``). A source or link target
the caller may not open is 422 ``source_not_found`` / ``target_not_found``,
the same as a missing one. See ``specivo.services.decision_service``.

``GET /`` filters: ``status`` (repeatable; ``current`` is proposed and
accepted), ``since`` / ``until`` (the day decided, or the day recorded when
none was given), ``decider`` (a login or a name), ``q`` (title, statement,
rationale; a number also finds that decision), ``item`` (an issue or page:
the decisions taken there or linked to it) and ``exclude`` (a number to
leave out).

``GET /link-targets/``: issues and wiki pages a link can take, for the link
picker of the decision page (``decision_link_targets``).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.time_window import TIME_RANGE
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.security import get_current_user
from specivo.core.time_window import TimeWindow
from specivo.models.decision import Decision
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.decision import (
    DecisionCreate,
    DecisionLinkCreate,
    DecisionLinkOut,
    DecisionLinkTargetOut,
    DecisionOut,
    DecisionSupersede,
    DecisionUpdate,
    StatusFilter,
)
from specivo.services import decision_access, decision_link_targets, decision_relations
from specivo.services.decision_service import DecisionFilters, DecisionService, statuses_of
from specivo.services.decision_views import decisions_out

router = APIRouter(tags=["decisions"])
_decisions = DecisionService()

_BASE = "/projects/{project_key}/decisions"


async def _project(db: AsyncSession, project_key: str, user: User) -> Project:
    return await decision_access.project_for_reader(db, user, project_key)


async def _found(db: AsyncSession, project_key: str, number: int, user: User) -> tuple[Project, Decision]:
    project = await _project(db, project_key, user)
    return project, await _decisions.get(db, project, number)


async def _one(db: AsyncSession, decision: Decision, user: User) -> DecisionOut:
    return (await decisions_out(db, user, [decision]))[0]


def _list_filters(
    status_filter: list[StatusFilter] | None = Query(None, alias="status"),
    window: TimeWindow = TIME_RANGE,
    decider: str | None = Query(None, max_length=255, description="A decider's login or name"),
    q: str | None = Query(
        None,
        max_length=500,
        description="Text in the title, statement or rationale; a number (12 or #12) also finds that decision, first",
    ),
    item: str | None = Query(
        None, max_length=512, description="An issue (ACME-12) or page (wiki:ACME/slug): decisions tied to it"
    ),
    exclude: int | None = Query(None, ge=1, le=2_147_483_647, description="Leave out the decision with this number"),
) -> DecisionFilters:
    """The list's filters from the query string (see the module docstring)."""
    return DecisionFilters(
        statuses=statuses_of(status_filter), window=window, decider=decider, q=q, item=item, exclude_number=exclude
    )


@router.get(f"{_BASE}/", response_model=PaginatedResponse[DecisionOut])
async def list_decisions(
    project_key: str,
    filters: DecisionFilters = Depends(_list_filters),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[DecisionOut]:
    """The project's decisions you may read, newest number first; see the module docstring for the filters."""
    project = await _project(db, project_key, current_user)
    rows, total = await _decisions.page(db, current_user, project, filters, offset=offset, limit=limit)
    items = await decisions_out(db, current_user, rows)
    return PaginatedResponse(total_count=total, offset=offset, limit=limit, items=items)


@router.get(f"{_BASE}/link-targets/", response_model=list[DecisionLinkTargetOut])
async def decision_link_targets_list(
    project_key: str,
    q: str = Query("", max_length=300, description="An issue key or text, or wiki:KEY/text for pages only"),
    limit: int = Query(10, ge=1, le=25),
    offset: int = Query(0, ge=0, description="One page only: any offset past 0 answers an empty list"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[DecisionLinkTargetOut]:
    """Issues and wiki pages you may open that a link of this project's decisions can take."""
    project = await _project(db, project_key, current_user)
    if offset:
        return []
    found = await decision_link_targets.suggest(db, current_user, project, q, limit)
    return [DecisionLinkTargetOut(key=t.key, subject=t.subject, type=t.type) for t in found]


@router.post(f"{_BASE}/", response_model=DecisionOut, status_code=status.HTTP_201_CREATED)
async def create_decision(
    project_key: str,
    data: DecisionCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionOut:
    """Record a decision (``manage_decisions``); it gets the project's next number."""
    project = await _project(db, project_key, current_user)
    decision = await _decisions.create(db, project, data, current_user)
    return await _one(db, decision, current_user)


@router.get(f"{_BASE}/{{number}}/", response_model=DecisionOut)
async def get_decision(
    project_key: str,
    number: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionOut:
    """One decision; its source and links only as far as you may open them."""
    _project_row, decision = await _found(db, project_key, number, current_user)
    return await _one(db, decision, current_user)


@router.patch(f"{_BASE}/{{number}}/", response_model=DecisionOut)
async def update_decision(
    project_key: str,
    number: int,
    data: DecisionUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionOut:
    """Change a decision (``manage_decisions``); 409 ``conflict_lock_version`` for a stale ``lock_version``."""
    project, decision = await _found(db, project_key, number, current_user)
    decision = await _decisions.update(db, project, decision, data, current_user)
    return await _one(db, decision, current_user)


@router.delete(f"{_BASE}/{{number}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_decision(
    project_key: str,
    number: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete a decision (``manage_decisions``); its number is not used again."""
    project, decision = await _found(db, project_key, number, current_user)
    await _decisions.delete(db, project, decision, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(f"{_BASE}/{{number}}/supersede/", response_model=DecisionOut)
async def supersede_decision(
    project_key: str,
    number: int,
    data: DecisionSupersede,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionOut:
    """Mark this decision superseded by decision ``by``; 422 ``supersede_cycle`` / ``supersede_self``."""
    project, decision = await _found(db, project_key, number, current_user)
    old, _by = await decision_relations.supersede(
        db, project, decision, data.by, current_user, lock_version=data.lock_version
    )
    return await _one(db, old, current_user)


@router.post(f"{_BASE}/{{number}}/links/", response_model=DecisionLinkOut, status_code=status.HTTP_201_CREATED)
async def add_decision_link(
    project_key: str,
    number: int,
    data: DecisionLinkCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionLinkOut:
    """Link the decision to an issue or a page; 422 ``link_exists`` for a link it has."""
    project, decision = await _found(db, project_key, number, current_user)
    row = await decision_relations.link(db, project, decision, data.link_type, data.target, current_user)
    out = await _one(db, decision, current_user)
    shown = next((link for link in out.links if link.id == row.id), None)
    if shown is None:  # pragma: no cover - the writer could open the target a moment ago
        raise NotFoundError("Link not found")
    return shown


@router.delete(f"{_BASE}/{{number}}/links/{{link_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def remove_decision_link(
    project_key: str,
    number: int,
    link_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Remove a link of the decision (``manage_decisions``)."""
    project, decision = await _found(db, project_key, number, current_user)
    await decision_relations.unlink(db, project, decision, link_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
