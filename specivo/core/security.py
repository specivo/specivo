"""Authentication dependencies: JWT + API key resolution.

This module provides:
- ``get_current_user``: FastAPI dependency that resolves the authenticated user
  from either a JWT access token or an API key.
- ``blocklist_token`` / ``blocklist_access_token`` / ``is_token_blocked``: Redis
  JWT blocklist helpers.
- ``mark_sessions_revoked`` / ``is_access_token_revoked``: Redis revoked-session
  markers (``revoked_session:{sid}``) written by ``SessionService.revoke``.

Resolution order in ``get_current_user``:
1. ``Authorization: Bearer <token>`` header
   - Starts with ``spv_`` → API key auth
   - Otherwise → JWT auth
2. ``access_token`` cookie → JWT auth
3. Neither → 401 Unauthorized

JWT validation steps (order matters):
1. Decode + verify signature and expiry (PyJWT, HS256)
2. Check Redis for ``jwt_blocklist:{jti}`` and ``revoked_session:{sid}`` in one
   round trip — fail closed (deny) if Redis is down. A token without ``sid``
   (minted before the claim existed) is only checked by ``jti``.
3. Load user from DB by ``sub`` claim
4. Check ``user.status`` — only ``active`` and ``locked`` pass (locked blocks JWT per spec;
   the locked check is explicit below to return a meaningful error code)

API key validation delegates to ``ApiKeyService.authenticate``, which:
- Allows locked users (locking is brute-force protection, not agent access control)
- Blocks deactivated users

Forced password change: a user carrying ``must_change_password`` is refused every
API path except the handful listed in ``PASSWORD_CHANGE_EXEMPT_SUFFIXES``. The
check runs on the JWT and cookie paths only — an agent holding a valid API key
must never start failing because of a flag on a row it does not own. The web
layer does not use this refusal at all:
``specivo.web.deps.get_current_user_optional`` resolves the same user through
``authenticate_request(..., enforce_password_change=False)`` and redirects it to
the change-password page instead.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import jwt
from fastapi import Depends, Request, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.account_status import require_session_account
from specivo.core.client_ip import get_client_ip
from specivo.core.config import get_settings
from specivo.core.constants import API_KEY_PREFIX, JWT_ALGORITHM
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AnonymousAccessDeniedError, AppError
from specivo.core.middleware import ANONYMOUS_READER_STATE_KEY
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.utils import utcnow
from specivo.models.user import User
from specivo.services.agent_session_service import AgentSessionService
from specivo.services.api_key_service import ApiKeyService

logger = logging.getLogger(__name__)

_api_key_service = ApiKeyService()
_agent_session_service = AgentSessionService()

# ---------------------------------------------------------------------------
# Redis JWT blocklist
# ---------------------------------------------------------------------------

_BLOCKLIST_PREFIX = "jwt_blocklist:"


async def blocklist_token(jti: str, ttl_seconds: int) -> None:
    """Add a JWT ID to the Redis blocklist with the given TTL.

    Silent no-op if Redis is unavailable (logs a warning).
    """
    if ttl_seconds <= 0:
        return
    try:
        from specivo.core.redis import get_redis

        redis = await get_redis()
        await redis.setex(f"{_BLOCKLIST_PREFIX}{jti}", ttl_seconds, "1")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis blocklist write failed (jti=%s): %s", jti, exc)


async def blocklist_access_token(token: str) -> None:
    """Blocklist an access JWT for the rest of its lifetime.

    Only a token this instance signed is acted on: the signature is verified
    so a forged token cannot plant arbitrary ``jti`` keys in Redis. An expired
    or invalid token is ignored, since ``get_current_user`` refuses it anyway.
    """
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[JWT_ALGORITHM])
    except jwt.InvalidTokenError:
        return
    jti = payload.get("jti")
    exp = payload.get("exp")
    if not jti or not isinstance(exp, int | float):
        return
    # +1 so the key outlives the token even when exp falls mid-second.
    await blocklist_token(str(jti), int(exp - utcnow().timestamp()) + 1)


async def is_token_blocked(jti: str) -> bool:
    """Return True if the JWT ID is in the Redis blocklist.

    Returns True (blocked / deny) if Redis is unavailable.  A security
    mechanism that silently degrades to "allow everything" defeats its
    purpose.  API key auth (which does not use the Redis blocklist)
    remains available as a fallback for agents and CI.
    """
    return await is_access_token_revoked(jti, None)


# ---------------------------------------------------------------------------
# Revoked sessions
# ---------------------------------------------------------------------------

REVOKED_SESSION_PREFIX = "revoked_session:"


async def mark_sessions_revoked(session_ids: Iterable[uuid.UUID | str]) -> None:
    """Mark sessions revoked in Redis, so their access tokens stop working now.

    Each key lives as long as an access token does: every token carrying the
    ``sid`` was minted before the revocation (its refresh rows are gone, so no
    newer one can be minted) and has expired by the time the key does.

    A Redis failure is logged and swallowed, like :func:`blocklist_token`: the
    refresh rows are already deleted, so the session still ends when its
    current access token expires.
    """
    session_ids = list(session_ids)
    keys = [f"{REVOKED_SESSION_PREFIX}{sid}" for sid in session_ids]
    if not keys:
        return
    ttl = get_settings().access_token_expire_minutes * 60 + 1
    try:
        from specivo.core.redis import get_redis

        redis = await get_redis()
        async with redis.pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.setex(key, ttl, "1")
            await pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis revoked-session write failed (%d sessions): %s", len(keys), exc)

    # Close the WebSockets of these sessions on every API process now.
    from specivo.realtime.control import sessions_revoked

    await sessions_revoked(session_ids)


async def is_access_token_revoked(jti: str | None, sid: str | None) -> bool:
    """Return True if the token's ``jti`` is blocklisted or its session revoked.

    Both keys are checked with a single ``EXISTS``. Fails closed: an
    unreachable Redis denies the token, like :func:`is_token_blocked`.
    """
    keys = []
    if jti:
        keys.append(f"{_BLOCKLIST_PREFIX}{jti}")
    if sid:
        keys.append(f"{REVOKED_SESSION_PREFIX}{sid}")
    if not keys:
        return False
    try:
        from specivo.core.redis import get_redis

        redis = await get_redis()
        return bool(await redis.exists(*keys) > 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis blocklist unavailable — denying JWT auth (fail-closed): %s", exc)
        return True


@dataclass(frozen=True, slots=True)
class AccessTokenSession:
    """The session an access JWT names, as read by :func:`access_token_session`."""

    session_id: uuid.UUID
    user_id: int | None
    expired: bool


def access_token_session(token: str | None) -> AccessTokenSession | None:
    """Return the session (``sid``) of an access JWT this instance signed, else ``None``.

    The signature is verified, so a forged token cannot name a session.
    Expiry is not enforced but reported: an expired token may be old or
    leaked, so a caller must not act on its ``sid`` alone (see
    ``AuthService.end_browser_session``).
    """
    if not token:
        return None
    try:
        payload = jwt.decode(
            token, get_settings().secret_key, algorithms=[JWT_ALGORITHM], options={"verify_exp": False}
        )
        sid = payload.get("sid")
        if not sid:
            return None
        session_id = uuid.UUID(str(sid))
        exp = payload.get("exp")
        # Same rule as PyJWT's own check (no leeway): expired once exp <= now.
        expired = not isinstance(exp, int | float) or exp <= utcnow().timestamp()
        sub = payload.get("sub")
        user_id = int(sub) if sub is not None and str(sub).isdigit() else None
        return AccessTokenSession(session_id=session_id, user_id=user_id, expired=expired)
    except jwt.InvalidTokenError, ValueError:
        return None


async def request_session(request: Request, db: AsyncSession) -> tuple[int, uuid.UUID] | None:
    """``(user id, session id)`` of the session this request carries, or ``None`` (an API key, no session).

    Read from a live access token: the one the silent refresh just minted,
    else the ``Authorization: Bearer`` JWT, else the ``access_token`` cookie.
    The signature is verified and an expired token does not count. Without
    one, the session of the ``refresh_token`` cookie is used. Revocation is
    not checked here: callers use the answer to *spare* a session or to key
    something to it, never to authenticate.
    """
    refreshed = getattr(request.state, "refreshed_tokens", None)
    token: str | None = refreshed.get("access_token") if isinstance(refreshed, dict) else None
    if token is None:
        header = request.headers.get("Authorization", "")
        bearer = header[len("Bearer ") :] if header.startswith("Bearer ") else ""
        token = bearer if bearer and not bearer.startswith(API_KEY_PREFIX) else request.cookies.get("access_token")
    found = access_token_session(token)
    if found is not None and not found.expired and found.user_id is not None:
        return found.user_id, found.session_id
    refresh_raw = request.cookies.get("refresh_token")
    if not refresh_raw:
        return None
    import hashlib

    from specivo.services.session_service import SessionService

    row = await SessionService().session_for_refresh_token(db, hashlib.sha256(refresh_raw.encode()).hexdigest())
    return (row[1], row[0]) if row is not None else None


async def request_session_id(request: Request, db: AsyncSession, user_id: int) -> uuid.UUID | None:
    """The session ``user_id`` made this request with (:func:`request_session`), or ``None``."""
    found = await request_session(request, db)
    return found[1] if found is not None and found[0] == user_id else None


# ---------------------------------------------------------------------------
# Forced password change
# ---------------------------------------------------------------------------

# What a user with ``must_change_password`` may still reach. Entries are path
# suffixes matched after the configured stealth prefix, built the same way
# ``CSRFMiddleware`` builds its own exempt list.
#
# - change-password is the way out, so it has to be reachable.
# - logout and logout-all: leaving must always be possible. An account somebody
#   else set a password on is exactly the account whose owner may want out.
# - refresh: a browser sitting on the change-password page long enough for its
#   access token to expire would otherwise lose the session mid-flow, and the
#   silent refresh runs through this dependency.
# - health: it carries no auth dependency today, so nothing here can reach it.
#   It is listed anyway because a liveness probe must never depend on the state
#   of whichever account happens to be calling.
PASSWORD_CHANGE_EXEMPT_SUFFIXES = (
    "/api/v1/auth/change-password/",
    "/api/v1/auth/logout/",
    "/api/v1/auth/logout-all/",
    "/api/v1/auth/refresh/",
    "/health/",
)


def is_password_change_exempt(path: str) -> bool:
    """Return True if *path* stays reachable while a password change is forced."""
    from specivo.core.app_url import base_path

    sp = base_path()
    return any(path.startswith(sp + suffix) for suffix in PASSWORD_CHANGE_EXEMPT_SUFFIXES)


def _enforce_password_change(user: User, request: Request) -> None:
    """Refuse *user* unless the request is for one of the exempt paths.

    Only ever called on the JWT and cookie paths. API key authentication is
    deliberately left alone: an agent's access must not depend on a flag set
    for the benefit of whoever signs in with a password.
    """
    if not user.must_change_password:
        return
    if is_password_change_exempt(request.url.path):
        return
    raise AppError(
        code="password_change_required",
        message=(
            "This account must set a new password before it can be used. "
            "POST the current and new password to /api/v1/auth/change-password/."
        ),
        status_code=403,
    )


# ---------------------------------------------------------------------------
# JWT decoding helper
# ---------------------------------------------------------------------------


async def _authenticate_jwt(token: str, db: AsyncSession) -> User:
    """Validate a JWT access token and return the associated User.

    Raises ``AppError(401)`` on any validation failure.
    """
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise AppError(  # noqa: B904
            code="auth_token_expired",
            message="Access token has expired",
            status_code=401,
        )
    except jwt.InvalidTokenError:
        raise AppError(  # noqa: B904
            code="auth_token_invalid",
            message="Invalid access token",
            status_code=401,
        )

    # Check the jti blocklist and the session's revocation marker (fail closed).
    # A token minted before the sid claim existed is checked by jti only.
    jti = payload.get("jti")
    sid = payload.get("sid")
    if await is_access_token_revoked(str(jti) if jti else None, str(sid) if sid else None):
        raise AppError(
            code="auth_token_revoked",
            message="Access token has been revoked",
            status_code=401,
        )

    # Load user from DB (sub is stored as string, convert to int)
    sub = payload.get("sub")
    if not sub:
        raise AppError(
            code="auth_token_invalid",
            message="Token missing subject claim",
            status_code=401,
        )
    try:
        user_id = int(sub)
    except ValueError, TypeError:
        raise AppError(code="auth_token_invalid", message="Invalid subject claim", status_code=401)  # noqa: B904

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if user is None:
        raise AppError(
            code="auth_token_invalid",
            message="User not found",
            status_code=401,
        )

    # Nobody signs in as a ``$`` system account; locked and unverified accounts
    # cannot use a session (locking blocks JWT, not API keys).
    require_session_account(user)

    return user


# ---------------------------------------------------------------------------
# Silent refresh helper (shared between get_current_user and
# get_current_user_optional)
# ---------------------------------------------------------------------------


async def try_silent_refresh(request: Request, db: AsyncSession) -> User | None:
    """Attempt a silent JWT refresh using the ``refresh_token`` cookie.

    Returns the refreshed ``User`` and stores the new tokens on
    ``request.state.refreshed_tokens`` so ``TokenRefreshMiddleware`` can
    attach ``Set-Cookie`` headers to the outgoing response.

    Returns ``None`` when:
    - no ``refresh_token`` cookie is present
    - the refresh token is expired/invalid/revoked
    - the underlying ``AuthService.refresh`` call fails for any reason

    This helper is only meaningful for cookie-based sessions.  Callers on
    the ``Authorization: Bearer`` path (JWT or API key) should not invoke
    it — those clients manage their own tokens.
    """
    refresh_token_raw = request.cookies.get("refresh_token")
    if not refresh_token_raw:
        return None

    try:
        from specivo.core.config import get_settings
        from specivo.services.auth_service import AuthService

        settings = get_settings()

        # Carry forward the "remember me" preference from the (expired)
        # access token if we can still decode it without verifying exp.
        remember = True
        old_access = request.cookies.get("access_token")
        if old_access:
            try:
                payload = jwt.decode(
                    old_access,
                    settings.secret_key,
                    algorithms=[JWT_ALGORITHM],
                    options={"verify_exp": False},
                )
                remember = payload.get("rem", True)
            except Exception:  # noqa: BLE001, S110
                pass

        svc = AuthService()
        access_token, new_refresh_token, refreshed_user = await svc.refresh(
            session=db,
            refresh_token_raw=refresh_token_raw,
            remember=remember,
        )

        request.state.refreshed_tokens = {
            "access_token": access_token,
            "refresh_token": new_refresh_token,
            "remember": remember,
        }
        return refreshed_user
    except Exception:
        logger.debug("Silent token refresh failed", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Main dependency
# ---------------------------------------------------------------------------


async def _track_agent_session(request: Request, db: AsyncSession, api_key_id: int, user_id: int) -> None:
    """Open or extend the agent session of an API key call; never blocks authentication.

    The session's id is left in ``request.state.agent_session_id``.

    A client's own housekeeping (``X-Agent-Background: 1``, e.g. a sync poll) is no agent
    work: it opens or extends no session. ``X-Agent-Session-Id`` files the call under the
    client's session of that id.

    A push to an ingest endpoint, or its discovery ``GET``
    (``specivo.core.api_audit.is_ingest_call``), is a reporter's housekeeping
    too: it opens no session and leaves ``request.state.agent_session_id``
    unset. The pushes audit themselves per batch.
    """
    from specivo.core.api_audit import is_ingest_call

    if _is_background(request) or is_ingest_call(request.scope):
        return
    try:
        agent_session = await _agent_session_service.get_or_create_session(
            session=db,
            api_key_id=api_key_id,
            user_id=user_id,
            user_agent=request.headers.get("User-Agent"),
            external_id=_client_session_header(request),
        )
        # Writers that record where a row came from (time entries) read it here.
        request.state.agent_session_id = agent_session.id
    except Exception as exc:  # noqa: BLE001
        # Agent session tracking is non-critical — never block auth
        logger.warning("Agent session tracking failed: %s", exc)


def _is_background(request: Request) -> bool:
    """Whether a REST call says it is the client's background housekeeping, not agent work."""
    return (request.headers.get("X-Agent-Background") or "").strip().lower() in ("1", "true", "yes")


def _client_session_header(request: Request) -> str | None:
    """The client's own session id a REST call names (``X-Agent-Session-Id``), when well formed."""
    from specivo.services.agent_session_service import EXTERNAL_SESSION_ID_RE

    value = (request.headers.get("X-Agent-Session-Id") or "").strip()
    return value if value and EXTERNAL_SESSION_ID_RE.fullmatch(value) else None


async def get_current_user(
    request: Request,
    db: AsyncSession = DB_SESSION,
) -> User:
    """FastAPI dependency: resolve the current user from JWT or API key.

    Thin wrapper over :func:`authenticate_request` with the forced
    password-change gate on, which is what every JSON API endpoint wants.
    """
    return await authenticate_request(request, db)


async def get_account_user(current_user: User = Depends(get_current_user)) -> User:
    """FastAPI dependency: the current user, for account-wide operations.

    Refuses (403) an API key limited to some projects: managing API keys,
    sessions or the password reaches beyond any project, and a limited key
    must not be able to mint itself an unlimited one
    (``specivo.services.api_key_scope``).
    """
    from specivo.services.api_key_scope import require_unlimited_key

    require_unlimited_key()
    return current_user


async def authenticate_request(
    request: Request,
    db: AsyncSession,
    *,
    enforce_password_change: bool = True,
) -> User:
    """Resolve the current user from JWT or API key.

    *enforce_password_change* is switched off by the web layer, which needs the
    resolved user in order to redirect it to the change-password page; a 403
    raised here would reach ``get_current_user_optional`` as "not signed in"
    and send a forced user to the login page instead.

    Resolution order:
    1. ``Authorization: Bearer <token>`` header
       - Starts with ``spv_`` → API key auth
       - Otherwise → JWT auth
    2. ``access_token`` cookie → JWT auth
       - If the cookie is missing or the JWT has expired, attempt a silent
         refresh using the ``refresh_token`` cookie.
    3. Neither → 401 Unauthorized

    Returns the authenticated ``User`` model instance; a session or login
    token also marks it signed in for the request (``acting_principal.sign_in``).
    Raises ``AppError(401)`` on any auth failure.
    """
    from specivo.services import acting_principal

    auth_header = request.headers.get("Authorization", "")
    token: str | None = None
    use_api_key = False
    from_cookie = False

    if auth_header.startswith("Bearer "):
        token = auth_header[len("Bearer ") :]
        use_api_key = token.startswith(API_KEY_PREFIX)
    else:
        # Fall back to cookie
        token = request.cookies.get("access_token")
        from_cookie = True

    if not token:
        # Cookie-based sessions may still recover via silent refresh
        # (browser dropped the short-lived access_token cookie but kept
        # the long-lived refresh_token).
        if from_cookie:
            refreshed = await try_silent_refresh(request, db)
            if refreshed is not None:
                if enforce_password_change:
                    _enforce_password_change(refreshed, request)
                return acting_principal.sign_in(refreshed)
        # Not audited: a request without credentials is routine (a signed-out
        # tab, a probe), and would be one row per request.
        raise AppError(
            code="unauthorized",
            message="Authentication required",
            status_code=401,
        )

    if use_api_key:
        client_ip = get_client_ip(request)
        try:
            user, api_key = await _api_key_service.authenticate(
                session=db,
                raw_key=token,
                client_ip=client_ip,
            )
        except AppError as exc:
            await _log_auth_failure(db, exc.code, request)
            raise
        # No API key can name the anonymous row or another ``$`` system
        # account: ApiKeyService refuses to create or accept one. Refused again
        # here so that "get_current_user never returns a system principal"
        # does not quietly depend on that staying true.
        if user.is_system_principal:
            await _log_auth_failure(db, "api_key_invalid", request)
            raise AppError(code="api_key_invalid", message="Invalid API key", status_code=401)

        # A project-limited key reaches only its projects for the rest of the
        # request: every access decision reads the limit from the context
        # (specivo.services.api_key_scope); ApiKeyScopeMiddleware drops it.
        from specivo.services.api_key_scope import activate_api_key_scope

        await activate_api_key_scope(db, api_key)
        request.state.api_key_id = api_key.id
        # Who made the call, for the REST request audit (specivo.core.api_audit).
        request.state.api_audit_actor = {
            "auth": "api_key",
            "user_id": user.id,
            "api_key_id": api_key.id,
            "api_key_name": api_key.name,
        }

        await _track_agent_session(request, db, api_key.id, user.id)
        # Who acts, and for whom (specivo.services.acting_principal), dropped with the scope above;
        # an agent whose person is not active is refused here (403), on every route.
        agent_session_id = getattr(request.state, "agent_session_id", None)
        await acting_principal.activate_checked(db, user, api_key, agent_session_id)

        # No forced password-change check here, deliberately: an API key is not
        # a password, and an agent holding a valid one must not start failing
        # because somebody flagged the row it authenticates as.
        return user

    try:
        user = await _authenticate_jwt(token, db)
    except AppError as exc:
        # Silent refresh for cookie-based sessions when the JWT is
        # present but expired.  Never invoked on the Authorization:
        # Bearer path — those callers manage their own tokens.
        if from_cookie and exc.code == "auth_token_expired":
            refreshed = await try_silent_refresh(request, db)
            if refreshed is not None:
                if enforce_password_change:
                    _enforce_password_change(refreshed, request)
                return acting_principal.sign_in(refreshed)
            # Not audited: a browser session that ran out is routine.
            raise
        await _log_auth_failure(db, "invalid_jwt", request)
        raise

    if not from_cookie:
        # A bearer token (not a browser session): audited like an API key.
        request.state.api_audit_actor = {"auth": "token", "user_id": user.id}

    if enforce_password_change:
        _enforce_password_change(user, request)
    return acting_principal.sign_in(user)


# ---------------------------------------------------------------------------
# Reader dependency: the one place the anonymous principal enters a request
# ---------------------------------------------------------------------------

# The GET routes that may be served to a visitor without an account, as the
# path templates FastAPI registers them under (before any stealth prefix).
#
# This is the whole surface anonymous access has. A route joins it by being
# written here *and* by depending on ``get_reader``; the contract test in
# ``tests/integration/test_anonymous_route_contract.py`` fails when the two
# disagree, so a new route cannot drift into the set by accident, and one
# listed here cannot quietly stop being served.
ANONYMOUS_READ_ROUTES: frozenset[str] = frozenset(
    {
        "/api/v1/projects/",
        "/api/v1/projects/{project_key}/issues/",
        "/api/v1/issues/{issue_ref}/",
        "/api/v1/projects/{project_key}/wiki/{slug}/",
        "/api/v1/search/",
    }
)

# Per-IP budget for anonymous reads, kept in its own Redis bucket so a
# crawler cannot spend a signed-in user's allowance or vice versa. Searches
# are metered separately, for everyone (specivo.core.search_limits).
ANONYMOUS_READ_RATE_LIMIT = (120, 60)

# How long a single statement may run for an anonymous visitor. Every query on
# the allowlisted routes is an indexed read that finishes far inside this; the
# limit is here so a crafted search cannot hold a connection open.
ANONYMOUS_STATEMENT_TIMEOUT_MS = 2000

# How far a visitor without an account may page through search results. The
# page is short and close to the surface so the result set cannot be walked
# wholesale. Every mode is served (keyword, semantic, hybrid); what bounds the
# embedding model's cost is the per-IP search budget, not the mode.
#
# Declared here rather than beside either caller because both enforce them and
# they must not drift: the JSON API refuses a request outside these bounds,
# while the search *page* narrows one to them, since a browser arrives with
# whatever the form put in the URL.
ANONYMOUS_SEARCH_MAX_LIMIT = 25
ANONYMOUS_SEARCH_MAX_OFFSET = 500


def presents_api_key(request: Request) -> bool:
    """Whether *request* authenticates with an API key, parsed as :func:`authenticate_request` does.

    Web pages are for browser sessions and never accept one
    (``specivo.web.deps.get_current_user_optional`` answers "not signed in"
    without resolving it): no page renders with the key's user, project limit
    or acting principal, and an agent's key refused on behalf of its person
    writes no audit row there. It still counts in :func:`has_credentials`, so
    such a request is never served as the anonymous visitor either. Never
    fall back to the session cookie for it: a request with a Bearer header
    is not CSRF-checked.
    """
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return scheme == "Bearer" and token.startswith(API_KEY_PREFIX)


def has_credentials(request: Request) -> bool:
    """Return True if the request carries anything that claims to be a credential.

    Deliberately asks "did the caller try to authenticate", not "did it
    work". A request holding a revoked API key or an expired token must be
    answered with 401, never quietly downgraded to an anonymous read — an
    agent whose key was revoked would otherwise keep receiving public data
    and skip every scope check, and would have no way to notice.
    """
    if request.headers.get("authorization", "").strip():
        return True
    if request.headers.get("x-api-key", "").strip():
        return True
    return bool(request.cookies.get("access_token") or request.cookies.get("refresh_token"))


async def resolve_anonymous_principal(db: AsyncSession) -> User | None:
    """Return the anonymous user row, or None when it must not be used.

    None means "there is nothing to serve without an account": either the
    instance switch is off, or the row is missing because the database was
    never migrated. The two are deliberately not told apart — a stranger
    learns nothing from either.
    """
    from specivo.services.anonymous_access_service import is_anonymous_access_enabled
    from specivo.services.anonymous_user_service import get_anonymous_user

    if not await is_anonymous_access_enabled(db):
        return None
    return await get_anonymous_user(db)


@asynccontextmanager
async def anonymous_read_scope(
    request: Request,
    response: Response,
    db: AsyncSession,
) -> AsyncIterator[None]:
    """Run a block as an anonymous visitor: metered, flagged and read-only.

    Shared by the JSON API (:func:`get_reader`) and the web pages
    (``specivo.web.deps.get_web_reader``) so the two cannot drift. Everything
    an anonymous request is subject to lives here and nowhere else:

    - the scope-state flag that makes ``AnonymousResponseHeadersMiddleware``
      mark the response uncacheable;
    - the per-IP read budget, applied after the flag so that a 429 is marked
      uncacheable too;
    - a savepoint marked ``transaction_read_only`` with a short statement
      timeout, so a handler attempting a write fails loudly instead of being
      committed, and a crafted query cannot hold a connection open.

    The savepoint is rolled back on the way out; ``SET LOCAL`` is scoped to it
    either way, so neither the read-only flag nor the statement timeout escapes
    into the surrounding transaction — which is what lets the same code run
    under the test suite's outer transaction.
    """
    setattr(request.state, ANONYMOUS_READER_STATE_KEY, True)
    await enforce_rate_limit(request, response, "anon_read", *ANONYMOUS_READ_RATE_LIMIT)

    savepoint = await db.begin_nested()
    try:
        await db.execute(text("SET LOCAL transaction_read_only = on"))
        await db.execute(text(f"SET LOCAL statement_timeout = {ANONYMOUS_STATEMENT_TIMEOUT_MS}"))
        yield
    finally:
        if savepoint.is_active:
            await savepoint.rollback()


async def get_reader(
    request: Request,
    response: Response,
    db: AsyncSession = DB_SESSION,
) -> AsyncGenerator[User]:
    """FastAPI dependency: the signed-in user, or the anonymous principal.

    Used only on the routes in :data:`ANONYMOUS_READ_ROUTES`. Three cases,
    and the middle one is the point of the whole dependency:

    - **Credentials present** — resolved by :func:`authenticate_request`,
      exactly as ``get_current_user`` would. Bad, expired or revoked
      credentials raise 401 from there and never reach the anonymous branch.
    - **No credentials at all** — the anonymous principal, but only while the
      instance switch is on. Otherwise ``AnonymousAccessDeniedError``, the
      same 401 every other anonymous refusal produces.
    - The anonymous row missing (an unmigrated database) is treated as the
      switch being off rather than as an error worth reporting to a stranger.

    An anonymous request then runs inside a savepoint marked
    ``transaction_read_only``, so any write a handler attempts fails loudly
    instead of being committed. The savepoint is rolled back on the way out;
    ``SET LOCAL`` is scoped to it either way, so neither the read-only flag
    nor the statement timeout escapes into the surrounding transaction — which
    is what lets the same code run under the test suite's outer transaction.
    """
    if has_credentials(request):
        yield await authenticate_request(request, db)
        return

    anonymous = await resolve_anonymous_principal(db)
    if anonymous is None:
        # Nothing to serve: either the switch is off, or the row is missing.
        # With the switch off this is just an unauthenticated request to a
        # protected route, which is what it was before this dependency
        # existed, and like ``get_current_user`` it is not audited: a request
        # without credentials is routine. Refusals that happen *because* of a
        # project's settings, once the switch is on, are routine too; see the
        # route handlers.
        raise AnonymousAccessDeniedError()

    async with anonymous_read_scope(request, response, db):
        yield anonymous


# ---------------------------------------------------------------------------
# Convenience helper: compute remaining TTL from a JWT exp claim
# ---------------------------------------------------------------------------


#: One ``auth_failure`` row per client address and reason in this many seconds.
AUTH_FAILURE_AUDIT_WINDOW_SECONDS = 60


async def first_auth_failure_in_window(ip: str | None, reason: str) -> bool:
    """Whether this is the first refusal for *ip* and *reason* in the window.

    A ``SET NX EX`` in Redis, so a script retrying a bad token or key writes
    one row a minute, not one per request. When Redis cannot be asked the
    answer is yes: losing the throttle is better than losing the row.
    """
    try:
        from specivo.core.redis import get_redis

        redis = await get_redis()
        key = f"audit:auth_failure:{ip or '-'}:{reason}"
        return bool(await redis.set(key, "1", nx=True, ex=AUTH_FAILURE_AUDIT_WINDOW_SECONDS))
    except Exception:
        logger.debug("Auth failure audit throttle unavailable", exc_info=True)
        return True


async def _log_auth_failure(db: AsyncSession, reason: str, request: Request) -> None:
    """Log a refused credential (a bad API key or token) to the security audit trail.

    Only credentials that were presented and refused are recorded, at most
    once a minute per client address and reason; a request with no
    credentials and an expired browser session are routine and are not.

    Non-critical — swallows exceptions to never block auth flow.
    Uses batch mode (request.state.audit_events) when available so the
    AuditBatchMiddleware flushes the event in its own session after the
    response, surviving the outer transaction rollback caused by the 401 error.
    """
    try:
        from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

        audit = SecurityAuditService()
        info = audit.request_info(request)
        if not await first_auth_failure_in_window(info["ip_address"], reason):
            return
        await audit.log_event(
            session=db,
            event_type=AuditEvent.AUTH_FAILURE,
            user_id=None,
            ip_address=info["ip_address"],
            request_id=info["request_id"],
            user_agent=info["user_agent"],
            details={"reason": reason},
            request=request,
        )
    except Exception:
        logger.warning("Security audit logging failed for auth failure", exc_info=True)


def token_remaining_ttl(exp: int) -> int:
    """Return the number of seconds until the token expires (minimum 0)."""
    remaining = exp - int(utcnow().timestamp())
    return max(0, remaining)
