"""Admin credential broker API — external systems, credential issuance, audit.

Not mounted; not yet tested for release.

No response carries a secret: an external system's secrets are sent apart from
its ``config`` (which is refused when it holds one), sealed at rest and shown
only by name; a credential's raw token is returned once, by the issue call.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api, require_admin_session_api
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.credential import (
    CredentialAuditLogOut,
    CredentialIssueRequest,
    CredentialIssueResponse,
    ExternalSystemIn,
    ExternalSystemOut,
    ExternalSystemReactivated,
    ExternalSystemReactivationPreview,
    IssuedCredentialOut,
)
from specivo.services.credential_broker_service import CredentialBrokerService

router = APIRouter(tags=["admin"])
_service = CredentialBrokerService()


# ---------------------------------------------------------------------------
# External Systems
# ---------------------------------------------------------------------------


@router.post(
    "/admin/external-systems/",
    response_model=ExternalSystemOut,
    status_code=status.HTTP_201_CREATED,
)
async def register_system(
    data: ExternalSystemIn,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalSystemOut:
    """Register a new external system (admin only).

    A secret in ``config`` (by its key's name or its value's shape) is refused
    with 422 ``secret_in_config``; send it in ``secrets``.
    """
    system = await _service.register_system(
        db,
        system_type=data.system_type,
        name=data.name,
        config=data.config,
        secrets=data.secrets,
        actor=current_user,
        request=request,
    )
    return ExternalSystemOut.model_validate(system)


@router.get(
    "/admin/external-systems/",
    response_model=list[ExternalSystemOut],
)
async def list_systems(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[ExternalSystemOut]:
    """List all external systems (admin only)."""
    systems = await _service.list_systems(db)
    return [ExternalSystemOut.model_validate(s) for s in systems]


@router.post(
    "/admin/external-systems/{system_id}/deactivate/",
    response_model=ExternalSystemOut,
)
async def deactivate_system(
    system_id: int,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalSystemOut:
    """Switch an external system off (admin only).

    No credential is issued for it while it is off, and the ones issued earlier
    do not validate. Taking access away, so an admin API key may do it.
    """
    system = await _service.deactivate_system(db, system_id=system_id, actor=current_user, request=request)
    return ExternalSystemOut.model_validate(system)


@router.post(
    "/admin/external-systems/{system_id}/reactivate/",
    response_model=ExternalSystemReactivated,
)
async def reactivate_system(
    system_id: int,
    request: Request,
    current_user: User = Depends(require_admin_session_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalSystemReactivated:
    """Switch an external system on again (admin signed in with a session).

    Its credentials that have neither expired nor been revoked validate again,
    so this re-enables credentials: an API key cannot do it.
    """
    system, restored = await _service.reactivate_system(db, system_id=system_id, actor=current_user, request=request)
    return ExternalSystemReactivated(
        **ExternalSystemOut.model_validate(system).model_dump(), restored_credentials=restored
    )


@router.get(
    "/admin/external-systems/{system_id}/reactivation-preview/",
    response_model=ExternalSystemReactivationPreview,
)
async def preview_reactivation(
    system_id: int,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalSystemReactivationPreview:
    """Preview how many credentials would validate again if the system were reactivated."""
    count = await _service.preview_reactivation(db, system_id)
    return ExternalSystemReactivationPreview(restorable_credentials=count)


@router.delete(
    "/admin/external-systems/{system_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_system(
    system_id: int,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete an external system (admin only)."""
    await _service.delete_system(db, system_id=system_id, actor=current_user, request=request)


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


@router.post(
    "/admin/credentials/issue/",
    response_model=CredentialIssueResponse,
    status_code=status.HTTP_201_CREATED,
)
async def issue_credential(
    data: CredentialIssueRequest,
    request: Request,
    current_user: User = Depends(require_admin_session_api),
    db: AsyncSession = DB_SESSION,
) -> CredentialIssueResponse:
    """Issue a temporary credential to an active agent account (admin only).

    An unknown user is 404; a user who is not an agent account, or is not
    active, is 422 ``credential_agent_invalid``.
    """
    cred, raw_token = await _service.issue_credential(
        db,
        system_id=data.system_id,
        agent_user_id=data.agent_user_id,
        scope=data.scope,
        ttl_minutes=data.ttl_minutes,
        actor=current_user,
        request=request,
    )
    return CredentialIssueResponse(
        credential=IssuedCredentialOut.model_validate(cred),
        raw_token=raw_token,
    )


@router.post(
    "/admin/credentials/{credential_id}/revoke/",
    response_model=IssuedCredentialOut,
)
async def revoke_credential(
    credential_id: int,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> IssuedCredentialOut:
    """Revoke a credential (admin only).

    Revoking a credential that is already revoked returns it unchanged (its
    first ``revoked_at``) and writes no audit row.
    """
    cred = await _service.revoke_credential(db, credential_id=credential_id, actor=current_user, request=request)
    return IssuedCredentialOut.model_validate(cred)


@router.get(
    "/admin/credentials/",
    response_model=list[IssuedCredentialOut],
)
async def list_active_credentials(
    system_id: int | None = None,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[IssuedCredentialOut]:
    """List unexpired, unrevoked credentials of active systems (admin only)."""
    creds = await _service.list_active_credentials(db, system_id=system_id)
    return [IssuedCredentialOut.model_validate(c) for c in creds]


@router.get(
    "/admin/credentials/audit-log/",
    response_model=PaginatedResponse[CredentialAuditLogOut],
)
async def list_audit_logs(
    system_id: int | None = None,
    agent_user_id: int | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[CredentialAuditLogOut]:
    """List credential audit log entries, newest first, one page at a time (admin only)."""
    logs, total = await _service.list_audit_logs(
        db, system_id=system_id, agent_user_id=agent_user_id, offset=offset, limit=limit
    )
    return PaginatedResponse[CredentialAuditLogOut](
        total_count=total,
        offset=offset,
        limit=limit,
        items=[CredentialAuditLogOut.model_validate(entry) for entry in logs],
    )
