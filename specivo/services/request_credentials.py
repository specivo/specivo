"""A request's credentials checked again late in a long request, with the rules of the request start.

The auth dependency (``specivo.core.security.authenticate_request``) checks
the credentials once, when the request starts. A request that then reads a
long body (a meeting recording can take many minutes) checks them again
before it stores anything, from fresh rows, with the same checks and the same
answers (:func:`recheck_caller`; ``transcript_access.recheck``):

- **A browser session or a Bearer JWT**: the account may still sign in
  (``core.account_status.require_session_account``); the token's ``jti`` is
  not blocklisted and its session not marked revoked in Redis (fail closed,
  as at the start); and the session still has a live refresh row. The
  database is checked too because a revocation (logout, logout everywhere, an
  admin's revoke, a password change) deletes those rows for good, while the
  Redis marker lasts only one access-token lifetime, which a long upload can
  outlast. An access token that merely expired meanwhile is not refused: it
  was valid when the request started, and its session can still refresh it.
  A session whose refresh row passed its own (idle or absolute) expiry
  meanwhile has ended and is refused like a revoked one. A token without
  ``sid`` (minted before the claim existed) is checked by its ``jti`` only,
  as at the start.
- **An API key**: ``api_key_service.check_key_usable``, as at the start: the
  key is active and unexpired, the request's client address (``core.client_ip``,
  trusted proxies included) is in the key's IP allowlist, the account may use
  keys, and the SSO policy does not refuse its keys.

The session (a shared advisory lock, the one revocation takes exclusively),
the key and the account (``FOR SHARE``) stay locked until the request's
transaction ends, so none can be revoked between the check and the commit.
An API key caller that passes ``hold=False`` (chat ingest) reads them as fresh
but unlocked: see :func:`recheck_caller`.
The instance's SSO setting is not locked: switched on in those milliseconds,
it applies from the next request.

Every refusal has the status, code and message the request start gives for
the same cause: 401, except 403 for the key's IP allowlist and the SSO policy
for keys. It is audited as ``auth_failure`` exactly as at the start
(``core.refused_credential``). Without an HTTP request the caller is an MCP
tool: the key's IP allowlist is checked against the bound request context's
address and a refusal audited with ``source="mcp"``, as ``specivo.mcp.auth``
does at the start; a session is then only checked for its account.
"""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.access_tokens import access_token_claims, request_access_token
from specivo.core.account_status import require_session_account
from specivo.core.client_ip import get_client_ip
from specivo.core.exceptions import AppError, UnauthorizedError
from specivo.core.i18n import gettext as _
from specivo.core.redis import SERVICE_BUSY
from specivo.core.refused_credential import audit_refused_credential
from specivo.core.security import is_access_token_revoked, token_revoked
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_scope import activate_api_key_scope
from specivo.services.api_key_service import check_key_usable, refused_api_key_id
from specivo.services.security_audit_service import SecurityAuditService, current_request_info
from specivo.services.session_service import SessionService

_sessions = SessionService()


async def _audit(session: AsyncSession, reason: str, request: Request | None, api_key_id: int | None = None) -> None:
    """The ``auth_failure`` row the request start writes for the same refusal.

    Without an HTTP request the call is an MCP tool's: audited as MCP audits
    a refused key (``source="mcp"``), with the bound request context.
    """
    if request is None:
        await audit_refused_credential(session, reason, source="mcp", api_key_id=api_key_id)
        return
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
    if sid is None:
        return
    # Held until the transaction ends: a revocation cannot slip in between this check and the commit.
    await _sessions.lock_sessions(session, [sid], shared=True)
    if sid not in await _sessions.live_session_ids(session, [sid]):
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


async def recheck_api_key(
    session: AsyncSession, user: User, api_key_id: int, request: Request | None, *, hold: bool = True
) -> ApiKey:
    """The API key the request came with, read again; refused (401, or 403 as at the start) unless still usable.

    Without an HTTP request (an MCP call) the client address is the bound
    request context's, as the MCP key check reads it at the start.
    """
    # Held (FOR SHARE) until the transaction ends: not revoked or narrowed between this check and the commit.
    lock = {"read": True} if hold else None
    key = await session.get(ApiKey, api_key_id, populate_existing=True, with_for_update=lock)
    if key is None or key.user_id != user.id:
        # Deleted meanwhile: at the start an unknown key is ``api_key_invalid``, audited without an id.
        await _audit(session, "api_key_invalid", request)
        raise AppError(code="api_key_invalid", message=_("Invalid API key"), status_code=401)
    client_ip = get_client_ip(request) if request is not None else current_request_info()["ip_address"]
    try:
        await check_key_usable(session, key, user, client_ip)
    except AppError as exc:
        await _audit(session, exc.code, request, refused_api_key_id(exc))
        # The start's answer, without the key id the refusal carries for the audit row only.
        raise AppError(code=exc.code, message=exc.message, status_code=exc.status_code) from None
    return key


async def recheck_caller(session: AsyncSession, actor: User, request: Request | None, *, hold: bool = True) -> None:
    """Refused unless the caller may still act as it signed in; the key's project limit is read again.

    With *hold* the account and the key stay locked until the transaction
    ends, so neither is deactivated between this check and the commit. An
    account that makes many calls at once passes False: each sign-in may
    write its time of use to both rows and would wait for the running call.
    A key revoked in between then lets that one call finish.
    """
    lock = {"read": True} if hold else None
    current = await session.get(User, actor.id, populate_existing=True, with_for_update=lock)
    if current is None:
        raise UnauthorizedError(_("Your account is not active."))
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        await recheck_session(session, current, request)
        return
    key = await recheck_api_key(session, current, principal.api_key_id, request, hold=hold)
    await activate_api_key_scope(session, key)
    # A service account may have been given another person to work for meanwhile.
    await acting_principal.activate_checked(session, current, key, principal.agent_session_id)
