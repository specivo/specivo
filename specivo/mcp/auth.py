"""MCP auth bridge -- validates ``Bearer spv_...`` API keys for MCP HTTP transport.

Two-layer design for instant key revocation:

1. **Transport layer** (``SpvTokenVerifier``):
   Implements the MCP SDK's ``TokenVerifier`` protocol.  Called by
   Starlette auth middleware on every HTTP request (SSE GET/POST,
   Streamable HTTP POST), before the SDK reads a request body.  Checks
   the key against the DB (a key found usable from an address is not
   checked again from it for ``TRANSPORT_KEY_TTL_SECONDS``), so an
   unknown, revoked or expired key gets 401 with its body unread and
   opens no SSE stream; then stashes the raw key in ``mcp_raw_key_var``.

2. **Tool layer** (``authenticate_mcp_tool``):
   Called at the start of every tool invocation.  Re-validates the
   raw key against the DB, catching revoked / expired / deactivated
   keys even within a long-lived SSE session.

The raw key travels through a contextvar, never logged or exposed.

**Where a call came from.** Both transports hand each inbound message to
the server in the context of the HTTP request that carried it (the SDK's
context-aware streams), so a tool call runs with the audit context of its
own POST, not of the request that opened the session. The client address
checked against a key's IP allowlist, and the address and request id of a
refusal, are those of that POST (``current_request_info``).
"""

from __future__ import annotations

import contextvars
import hashlib
import logging
import time

from mcp.server.auth.provider import AccessToken, TokenVerifier
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import API_KEY_MIN_LENGTH, API_KEY_PREFIX, MCP_PENDING_CLIENT_ID
from specivo.core.exceptions import AppError
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService, refused_api_key_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Context variables
# ---------------------------------------------------------------------------

# Raw ``spv_...`` key for the current MCP request / session.
# Set by ``SpvTokenVerifier`` at transport level.
# Read by ``authenticate_mcp_tool`` at tool level.
mcp_raw_key_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("mcp_raw_key", default=None)

# Id of the user owning that key, as the transport's key check found it (None
# before it, or without the transport). Read by ``call_admission`` to count a
# person's calls over all their keys.
mcp_key_owner_var: contextvars.ContextVar[int | None] = contextvars.ContextVar("mcp_key_owner", default=None)

_api_key_svc = ApiKeyService()

#: How long a key found usable from an address passes the transport from it without a DB check.
#: Only the transport: every tool call checks the key again, so a revoked key does no more meanwhile.
TRANSPORT_KEY_TTL_SECONDS = 30.0
_MAX_USABLE_KEYS = 4096
#: (key principal, client address) -> (monotonic time until which the pair passes the transport, key owner's id).
_usable_keys: dict[tuple[str, str | None], tuple[float, int]] = {}


def key_principal(raw_key: str) -> str:
    """Return a stable, non-reversible identifier for an API key.

    Used as the ``AccessToken.subject`` so the SDK binds every MCP session
    to the key that opened it: a request presenting a different key for a
    live session id is answered as if the session did not exist. The
    domain prefix keeps it distinct from the stored key hash.
    """
    return hashlib.sha256(b"specivo-mcp-session-owner:" + raw_key.encode()).hexdigest()


async def _audit_refused_key(reason: str, api_key_id: int | None = None) -> None:
    """Record a refused key as ``auth_failure`` with ``source: mcp``, throttled per address and reason.

    See ``specivo.core.refused_credential.audit_refused_credential``: held by the
    request and written after the response, or written in a session of its
    own (the tool call's session rolls back when the key is refused).
    Throttled apart from REST, so a refusal on one path does not hide one
    on the other. *api_key_id* names a real key that was refused
    (``refused_api_key_id``), never an unknown one. Never raises, and never
    records the raw key.
    """
    try:
        from specivo.core.database import get_session_factory
        from specivo.core.refused_credential import audit_refused_credential

        # The session only names the engine for a row written at once; it opens no connection itself.
        async with get_session_factory()() as session:
            await audit_refused_credential(session, reason, source="mcp", api_key_id=api_key_id)
    except Exception:
        logger.warning("Security audit logging failed for a refused MCP key", exc_info=True)


async def _authenticate(session: AsyncSession, raw_key: str, *, touch: bool = True) -> tuple[User, ApiKey]:
    """Check *raw_key* from the address of the current request; audit and re-raise a refusal."""
    from specivo.services.security_audit_service import current_request_info

    client_ip = current_request_info()["ip_address"]
    try:
        return await _api_key_svc.authenticate(session, raw_key, client_ip=client_ip, touch=touch)
    except AppError as exc:
        await _audit_refused_key(exc.code, refused_api_key_id(exc))
        raise


# ---------------------------------------------------------------------------
# Transport-level auth  (MCP SDK TokenVerifier protocol)
# ---------------------------------------------------------------------------


class SpvTokenVerifier(TokenVerifier):
    """Key gate at the HTTP transport level, run before the SDK reads a body.

    A malformed key is refused without a DB hit; a well-formed one is
    checked against the DB (``_usable_at_transport``), so a request with an
    unknown, revoked or expired key costs no body read and opens no stream.
    The raw key is stashed in ``mcp_raw_key_var`` so every tool call
    authenticates it again via ``authenticate_mcp_tool``, the gate that
    catches a key revoked within the transport's short cache.
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        if not token.startswith(API_KEY_PREFIX) or len(token) < API_KEY_MIN_LENGTH:
            await _audit_refused_key("api_key_invalid")
            return None
        owner = await _usable_at_transport(token)
        if owner is None:
            return None

        # Stash the raw key -- tool-level auth will validate against DB.
        mcp_raw_key_var.set(token)
        mcp_key_owner_var.set(owner)

        return AccessToken(
            token=token,
            client_id=MCP_PENDING_CLIENT_ID,
            scopes=["mcp"],
            expires_at=None,
            subject=key_principal(token),
        )


async def _usable_at_transport(raw_key: str) -> int | None:
    """The id of *raw_key*'s owner if it may use the transport from the current address; else None (audited)."""
    from specivo.services.security_audit_service import current_request_info

    entry = (key_principal(raw_key), current_request_info()["ip_address"])
    now = time.monotonic()
    until, owner = _usable_keys.get(entry, (0.0, 0))
    if until > now:
        return owner
    resolved = await resolve_key_owner(raw_key)
    if resolved is None:
        _usable_keys.pop(entry, None)
        return None
    if len(_usable_keys) >= _MAX_USABLE_KEYS:
        _usable_keys.clear()
    _usable_keys[entry] = (now + TRANSPORT_KEY_TTL_SECONDS, resolved[1])
    return resolved[1]


async def resolve_key_owner(raw_key: str, *, touch: bool = True) -> tuple[int, int] | None:
    """Return ``(api_key_id, user_id)`` for a usable key, else ``None``.

    Runs the full DB check (revoked, expired, deactivated user), so a
    session bound to a key that is no longer valid cannot be resumed.
    Used by the transport's key check, when an MCP session is opened and
    when one is rehydrated after a restart. Without *touch* the check does
    not count as use of the key (an open stream's periodic recheck).
    """
    from specivo.core.database import get_session_factory

    async with get_session_factory()() as session:
        try:
            user, api_key = await _authenticate(session, raw_key, touch=touch)
        except AppError:
            return None
        await session.commit()
        return api_key.id, user.id


# ---------------------------------------------------------------------------
# Tool-level auth  (called on every tool invocation)
# ---------------------------------------------------------------------------


async def authenticate_mcp_tool(session: AsyncSession) -> tuple[User, ApiKey]:
    """Re-authenticate the raw API key within *session*.

    This runs on **every** tool call, ensuring that a revoked or
    expired key is rejected immediately -- even mid-session on a
    long-lived SSE connection.

    Returns ``(user, api_key)`` or raises ``RuntimeError`` / ``AppError``.
    """
    raw_key = mcp_raw_key_var.get()
    if raw_key is None:
        raise RuntimeError("MCP request has no API key in context -- not authenticated")

    return await _authenticate(session, raw_key)
