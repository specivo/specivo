"""Admin API: mail sources, the ways incoming mail reaches the instance.

- ``GET    /admin/mail-sources/``: every source (no token, no secret).
- ``POST   /admin/mail-sources/``: create an HTTP source; the token, secret and
  URL are answered once.
- ``GET    /admin/mail-sources/{source_id}/``: one source.
- ``PATCH  /admin/mail-sources/{source_id}/``: rename, switch on or off.
- ``POST   /admin/mail-sources/{source_id}/rotate-secret/``: a new secret,
  answered once; the old one stops at once.
- ``DELETE /admin/mail-sources/{source_id}/``: delete it; its messages stay.

Global administrators only. Creating a source, rotating its secret and
switching it on mint or reopen a way in, so they need a signed-in browser
session (``require_admin_session_api``); renaming, switching off and deleting
take access away and stay possible with an admin API key. Every change is
audited (``mail_source_*``). The logic is in
``specivo.services.inbound_mail.sources.admin``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response

from specivo.api.v1.admin import require_admin_api, require_admin_session_api
from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.schemas.inbound_mail import (
    MailSourceCreate,
    MailSourceCreated,
    MailSourceOut,
    MailSourceSecretRotated,
    MailSourceUpdate,
)
from specivo.services.browser_session import require_browser_session
from specivo.services.inbound_mail.sources.admin import MailSourceService
from specivo.services.inbound_mail.sources.http import inbound_url

router = APIRouter(prefix="/admin/mail-sources", tags=["admin"])
_service = MailSourceService()

_FORBIDDEN: dict[int | str, dict[str, Any]] = {
    403: {"description": "Not a global administrator, or an API key where a signed-in session is needed"}
}
_NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "No such source"}}


@router.get("/", response_model=list[MailSourceOut], summary="List mail sources (admin only)", responses=_FORBIDDEN)
async def list_mail_sources(
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> list[MailSourceOut]:
    """Every source, oldest first, without tokens or secrets."""
    return [MailSourceOut.model_validate(s) for s in await _service.list_all(db)]


@router.post(
    "/",
    response_model=MailSourceCreated,
    status_code=201,
    summary="Create an HTTP mail source (admin only, signed-in session)",
    responses={201: {"description": "Created: token, secret and URL are shown once"}, **_FORBIDDEN},
)
async def create_mail_source(
    body: MailSourceCreate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> MailSourceCreated:
    """Create an active HTTP source. It mints a credential, so no API key may."""
    minted = await _service.create_http(db, name=body.name, actor=admin, request=request)
    return MailSourceCreated(
        **MailSourceOut.model_validate(minted.source).model_dump(),
        token=minted.token,
        secret=minted.secret,
        url=inbound_url(minted.token),
    )


@router.get(
    "/{source_id}/",
    response_model=MailSourceOut,
    summary="Show a mail source (admin only)",
    responses={**_FORBIDDEN, **_NOT_FOUND},
)
async def read_mail_source(
    source_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> MailSourceOut:
    """One source, without its token or secret."""
    return MailSourceOut.model_validate(await _service.get(db, source_id))


@router.patch(
    "/{source_id}/",
    response_model=MailSourceOut,
    summary="Change a mail source (admin only)",
    responses={**_FORBIDDEN, **_NOT_FOUND},
)
async def update_mail_source(
    source_id: int,
    body: MailSourceUpdate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> MailSourceOut:
    """Rename or switch off with a key; switching a source on needs a signed-in session."""
    source = await _service.get(db, source_id)
    if body.is_active and not source.is_active:
        require_browser_session(admin.id)
    await _service.update(db, source, actor=admin, name=body.name, is_active=body.is_active, request=request)
    return MailSourceOut.model_validate(source)


@router.post(
    "/{source_id}/rotate-secret/",
    response_model=MailSourceSecretRotated,
    summary="Rotate an HTTP mail source's secret (admin only, signed-in session)",
    responses={**_FORBIDDEN, **_NOT_FOUND, 422: {"description": "Not an HTTP source"}},
)
async def rotate_mail_source_secret(
    source_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> MailSourceSecretRotated:
    """A new secret, shown once; the old one stops working at once."""
    source = await _service.get(db, source_id)
    secret = await _service.rotate_secret(db, source, actor=admin, request=request)
    return MailSourceSecretRotated(**MailSourceOut.model_validate(source).model_dump(), secret=secret)


@router.delete(
    "/{source_id}/",
    status_code=204,
    summary="Delete a mail source (admin only)",
    responses={**_FORBIDDEN, **_NOT_FOUND},
)
async def delete_mail_source(
    source_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> Response:
    """Delete the source; its messages stay, without a source. A key may: it takes access away."""
    source = await _service.get(db, source_id)
    await _service.delete(db, source, actor=admin, request=request)
    return Response(status_code=204)
