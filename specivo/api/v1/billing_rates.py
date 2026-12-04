"""Billing rates and the billing report (project-scoped). Not mounted by core."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.billing_rate import BillingRateCreate, BillingRateOut, BillingRateUpdate, BillingReportOut
from specivo.services import acting_principal, agent_write_guard
from specivo.services.billing_rate_service import BillingRateService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["billing-rates"])
_billing_service = BillingRateService()
_project_service = ProjectService()


async def _require_project_permission(
    db: AsyncSession, project_key: str, user: User, permission: Permission, request: Request, message: str
) -> Project:
    """Return the project *user* may open and holds *permission* in; 404 or 403 otherwise."""
    project = await _project_service.get_by_key(db, project_key)
    await _project_service.require_project_access(db, project, user)
    if not await check_permission(user, project.id, permission, db, request=request):
        await acting_principal.refuse_held_back_admin(db, user)
        raise PermissionDeniedError(message)
    return project


# Billing rates are project settings: there is no separate billing permission,
# so changing them takes ``manage_project``. Reading them takes
# ``view_time_entries``, like the billing report that applies them.
_MANAGE_RATES_DENIED = "You do not have permission to manage billing rates in this project"
_VIEW_RATES_DENIED = "You do not have permission to view billing rates in this project"


async def _rates_manager_project(db: AsyncSession, project_key: str, user: User, request: Request) -> Project:
    """The project whose rates *user* may change (``manage_project``); an agent's person needs it too."""
    project = await _require_project_permission(
        db, project_key, user, Permission.MANAGE_PROJECT, request, _MANAGE_RATES_DENIED
    )
    await agent_write_guard.project_setup_write(db, user, Permission.MANAGE_PROJECT, project.id)
    return project


# ---------------------------------------------------------------------------
# Billing rates (project-scoped)
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{project_key}/billing-rates/",
    response_model=BillingRateOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_billing_rate(
    project_key: str,
    data: BillingRateCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BillingRateOut:
    project = await _rates_manager_project(db, project_key, current_user, request)
    rate = await _billing_service.create_rate(db, project.id, data)
    return BillingRateOut.from_model(rate)


@router.get(
    "/projects/{project_key}/billing-rates/",
    response_model=list[BillingRateOut],
)
async def list_billing_rates(
    project_key: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[BillingRateOut]:
    project = await _require_project_permission(
        db, project_key, current_user, Permission.VIEW_TIME_ENTRIES, request, _VIEW_RATES_DENIED
    )
    rates = await _billing_service.list_rates(db, project.id)
    return [BillingRateOut.from_model(r) for r in rates]


@router.patch(
    "/projects/{project_key}/billing-rates/{rate_id}/",
    response_model=BillingRateOut,
)
async def update_billing_rate(
    project_key: str,
    rate_id: int,
    data: BillingRateUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BillingRateOut:
    project = await _rates_manager_project(db, project_key, current_user, request)
    rate = await _billing_service.update_rate(db, rate_id, project.id, data)
    return BillingRateOut.from_model(rate)


@router.delete(
    "/projects/{project_key}/billing-rates/{rate_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_billing_rate(
    project_key: str,
    rate_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    project = await _rates_manager_project(db, project_key, current_user, request)
    await _billing_service.delete_rate(db, rate_id, project.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Billing report (project-scoped)
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project_key}/billing-report/",
    response_model=BillingReportOut,
)
async def get_billing_report(
    project_key: str,
    request: Request,
    date_from: date = Query(...),
    date_to: date = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BillingReportOut:
    """Billable time in the period at the effective rates; requires ``view_time_entries`` (403 without it)."""
    project = await _project_service.get_by_key(db, project_key)
    await _project_service.require_project_access(db, project, current_user)
    if not await check_permission(current_user, project.id, Permission.VIEW_TIME_ENTRIES, db, request=request):
        raise PermissionDeniedError("You do not have permission to view time entries in this project")
    report = await _billing_service.billable_report(db, project, current_user, date_from, date_to)
    return BillingReportOut.from_report(report)
