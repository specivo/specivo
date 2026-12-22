"""A request's credentials checked again late in a long request, with the rules of the request start.

The auth dependency (``specivo.core.security.authenticate_request``) checks
the credentials once, when the request starts. A request that then reads a
long body (a meeting recording can take many minutes) checks them again
before it stores anything, from fresh rows, with the same checks and the same
answers (``transcript_access.recheck``):

- **A browser session or a Bearer JWT**: the account may still sign in
  (``core.account_status.require_session_account``); the token's ``jti`` is
  not blocklisted and its session not marked revoked in Redis (fail closed,
  as at the start); and the session still has a live refresh row. The
  database is checked too because a revocation (logout, logout everywhere, an
  admin's revoke, a password change) deletes those rows for good, while the
  Redis marker lasts only one access-token lifetime, which a long upload can
  outlast. An access token that merely expired meanwhile is not refused: it
  was valid when the request started, and its session can still refresh it.
- **An API key**: ``api_key_service.check_key_usable``, as at the start: the
  key is active and unexpired, the request's client address (``core.client_ip``,
  trusted proxies included) is in the key's IP allowlist, the account may use
  keys, and the SSO policy does not refuse its keys.

Every refusal is 401 with the code and message the request start gives for
the same cause (the start answers an IP allowlist or SSO policy refusal with
403: the credential was never good for the request; here it stopped being
good during it). It is audited as ``auth_failure`` exactly as at the start
(``core.refused_credential``) when there is an HTTP request. Without one
(MCP, tasks) the IP allowlist is not checked (there is no client address)
and nothing is audited, as for their other checks.
"""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.access_tokens import access_token_claims, request_access_token
from specivo.core.account_status import require_session_account
from specivo.core.client_ip import get_client_ip
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.redis import SERVICE_BUSY
from specivo.core.refused_credential import audit_refused_credential
from specivo.core.security import is_access_token_revoked, token_revoked
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services.api_key_service import check_key_usable, refused_api_key_id
from specivo.services.security_audit_service import SecurityAuditService
from specivo.services.session_service import SessionService

_sessions = SessionService()


async def _audit(session: AsyncSession, reason: str, request: Request, api_key_id: int | None = None) -> None:
    """The ``auth_failure`` row the request start writes for the same refusal."""
    await audit_refused_credential(session, reason, api_key_id=api_key_id, **SecurityAuditService.request_info(request))


async def _require_live_session(session: AsyncSession, user: User, request: Request) -> None:
    """401 ``auth_token_revoked`` unless the request's access token and its session are still good.

    A token without ``sid`` (minted before the claim existed) is checked by
    its ``jti`` only, as at the request start: it names no session.
    """
    found = access_token_claims(request_access_token(request))
    if found is None or found.user_id != user.id:
        raise token_revoked()
    sid = found.session_id
    if await is_access_token_revoked(found.token_id, str(sid) if sid else None):
        raise token_revoked()
    if sid is not None and sid not in await _sessions.live_session_ids(session, [sid]):
        raise token_revoked()


async def recheck_session(session: AsyncSession, user: User, request: Request | None) -> None:
    """401 unless *user* (a fresh row) may still act through the session the request came with.

    Without *request* only the account is checked (there is no token to read).
    """
    try:
        require_session_account(user)
        if request is not None:
            await _require_live_session(session, user, request)
    except AppError as exc:
        if request is not None and exc.code != SERVICE_BUSY:  # a busy server is not a bad token
            await _audit(session, "invalid_jwt", request)
        raise


async def recheck_api_key(session: AsyncSession, user: User, api_key_id: int, request: Request | None) -> ApiKey:
    """The API key the request came with, read again; 401 unless *user* may still use it from here."""
    key = await session.get(ApiKey, api_key_id, populate_existing=True)
    if key is None or key.user_id != user.id:
        # Deleted meanwhile: at the start an unknown key is ``api_key_invalid``, audited without an id.
        if request is not None:
            await _audit(session, "api_key_invalid", request)
        raise AppError(code="api_key_invalid", message=_("Invalid API key"), status_code=401)
    client_ip = get_client_ip(request) if request is not None else None
    try:
        await check_key_usable(session, key, user, client_ip, check_ip=request is not None)
    except AppError as exc:
        if request is not None:
            await _audit(session, exc.code, request, refused_api_key_id(exc))
        raise AppError(code=exc.code, message=exc.message, status_code=401) from None
    return key
