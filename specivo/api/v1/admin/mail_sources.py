"""Admin API: mail sources, the ways incoming mail reaches the instance.

- ``GET    /admin/mail-sources/``: every source (no token, no secret).
- ``POST   /admin/mail-sources/``: create an HTTP source; the token, secret and
  URL are answered once.
- ``POST   /admin/mail-sources/imap/``: create an IMAP source (mailbox settings
  and password; the password is never answered).
- ``GET    /admin/mail-sources/{source_id}/``: one source.
- ``PATCH  /admin/mail-sources/{source_id}/``: rename, switch on or off, set
  the storage share, trust ``Authentication-Results`` or not.
- ``POST   /admin/mail-sources/{source_id}/purge-raw/``: remove the source's
  stored raw mail of finished messages (``mail_source_raw_purged``).
- ``PATCH  /admin/mail-sources/{source_id}/imap/``: an IMAP source's mailbox
  settings or password.
- ``POST   /admin/mail-sources/{source_id}/test-connection/``: log in to an
  IMAP source's mailbox and select its folder, fetching nothing.
- ``POST   /admin/mail-sources/{source_id}/rotate-secret/``: a new secret,
  answered once; the old one stops at once.
- ``DELETE /admin/mail-sources/{source_id}/``: delete it; its messages stay.

Global administrators only. Creating a source, rotating its secret,
switching it on and changing an IMAP source's settings or password mint,
reopen or redirect a way in, as does changing whether a source's
``Authentication-Results`` headers are trusted, so they need a signed-in browser session
(``require_admin_session_api``); renaming, switching off, deleting and testing
the connection stay possible with an admin API key. Every change is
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
    ImapSourceCreate,
    ImapSourceUpdate,
    MailSourceConnectionCheck,
    MailSourceCreate,
    MailSourceCreated,
    MailSourceOut,
    MailSourceSecretRotated,
    MailSourceUpdate,
)
from specivo.schemas.inbound_mail_admin import MailSourcePurgedOut
from specivo.services.browser_session import require_browser_session
from specivo.services.inbound_mail.sources.admin import KEEP, MailSourceService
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


@router.post(
    "/imap/",
    response_model=MailSourceOut,
    status_code=201,
    summary="Create an IMAP mail source (admin only, signed-in session)",
    responses={201: {"description": "Created; the password is never answered"}, **_FORBIDDEN},
)
async def create_imap_mail_source(
    body: ImapSourceCreate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> MailSourceOut:
    """Create an active IMAP source. It stores a credential, so no API key may."""
    source = await _service.create_imap(
        db,
        name=body.name,
        config=body.config,
        password=body.password.get_secret_value(),
        actor=admin,
        request=request,
    )
    return MailSourceOut.model_validate(source)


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
    """Rename, switch off or set the share with a key; switching on, or any change of header trust, needs a session."""
    source = await _service.get(db, source_id)
    trust_changes = body.trust_auth_results is not None and body.trust_auth_results != source.trust_auth_results
    if (body.is_active and not source.is_active) or trust_changes:
        require_browser_session(admin.id)
    share: object = body.storage_share_mb if "storage_share_mb" in body.model_fields_set else KEEP
    await _service.update(
        db,
        source,
        actor=admin,
        name=body.name,
        is_active=body.is_active,
        storage_share_mb=share,
        trust_auth_results=body.trust_auth_results,
        request=request,
    )
    return MailSourceOut.model_validate(source)


@router.post(
    "/{source_id}/purge-raw/",
    response_model=MailSourcePurgedOut,
    summary="Remove a mail source's stored raw mail (admin only)",
    responses={**_FORBIDDEN, **_NOT_FOUND},
)
async def purge_mail_source_raw(
    source_id: int,
    request: Request,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> MailSourcePurgedOut:
    """Remove the raw files of the source's finished messages; their log rows stay. A key may: it removes data."""
    source = await _service.get(db, source_id)
    files = await _service.purge_raw(db, source, actor=admin, request=request)
    await db.commit()
    return MailSourcePurgedOut(files=files)


@router.patch(
    "/{source_id}/imap/",
    response_model=MailSourceOut,
    summary="Change an IMAP mail source's mailbox settings or password (admin only, signed-in session)",
    responses={
        **_FORBIDDEN,
        **_NOT_FOUND,
        422: {"description": "Not an IMAP source, or new settings without the password they need"},
    },
)
async def update_imap_mail_source(
    source_id: int,
    body: ImapSourceUpdate,
    request: Request,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: DbSession,
) -> MailSourceOut:
    """New settings or a new password. They decide where the stored password is sent, so no API key may."""
    source = await _service.get(db, source_id)
    password = body.password.get_secret_value() if body.password is not None else None
    await _service.update_imap(db, source, actor=admin, config=body.config, password=password, request=request)
    return MailSourceOut.model_validate(source)


@router.post(
    "/{source_id}/test-connection/",
    response_model=MailSourceConnectionCheck,
    summary="Test an IMAP mail source's connection (admin only)",
    responses={**_FORBIDDEN, **_NOT_FOUND, 422: {"description": "Not an IMAP source"}},
)
async def test_mail_source_connection(
    source_id: int,
    admin: Annotated[User, Depends(require_admin_api)],
    db: DbSession,
) -> MailSourceConnectionCheck:
    """Log in and select the folder, fetching nothing; the answer says whether it worked, or the error."""
    check = await _service.check_connection(db, await _service.get(db, source_id))
    return MailSourceConnectionCheck(ok=check.ok, error=check.error, reason=check.reason, messages=check.messages)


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
