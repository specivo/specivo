"""Admin API: a user's reply-by-e-mail addresses.

``POST /admin/users/{user_id}/reply-addresses/revoke/``: every reply address in
the person's earlier notifications stops working; new notifications carry
working ones. Audited as ``mail_reply_addresses_revoked``. Needs an
administrator in a signed-in browser session.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_session_api
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.anonymous_user_service import refuse_system_user
from specivo.services.mail_reply_revocation import revoke_mail_reply_addresses

router = APIRouter(tags=["admin-users"])


@router.post(
    "/admin/users/{user_id}/reply-addresses/revoke/",
    status_code=204,
    summary="Revoke every reply address of a user (admin signed in only)",
    responses={
        403: {"description": "Not an administrator, or called with an API key or a login token"},
        404: {"description": "No such user"},
    },
)
async def revoke_user_reply_addresses(
    user_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Every reply address in the person's earlier notifications stops working; new ones work."""
    target = await db.get(User, user_id)
    if target is None:
        raise NotFoundError(message=_("User not found"))
    refuse_system_user(target)
    await revoke_mail_reply_addresses(db, target, admin, request)
    await db.commit()
    return Response(status_code=204)
