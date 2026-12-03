"""Pure ASGI middleware for request ID propagation, security headers, CSRF, and audit batching.

Uses a raw ASGI middleware instead of BaseHTTPMiddleware to avoid
the extra task group that BaseHTTPMiddleware creates, which causes
"Future attached to a different loop" errors with asyncpg in tests.
"""

from __future__ import annotations

import contextvars
import dataclasses
import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from typing import TYPE_CHECKING, Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo.core.client_ip import client_ip_from_scope

if TYPE_CHECKING:
    from specivo.services.audit_throttle import HeldEvent

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "x-request-id"

# Security headers added to every HTTP response
_SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"x-xss-protection", b"1; mode=block"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"geolocation=(), microphone=(), camera=()"),
    # CSP: 'unsafe-eval' required by Alpine.js (standard build) for inline
    # x-data/x-on/x-bind expressions.  The CSP build was evaluated but is too
    # restrictive for real-world templates (no :class objects, no inline
    # ternaries, no property negation).  'unsafe-inline' needed for
    # style-src (inline style= attributes) and script-src (inline handlers
    # in a few legacy templates).
    #
    # connect-src is spelled out although default-src covers it: fetch, the
    # live-updates WebSocket (``{prefix}/ws/``, same origin) and nothing else.
    # CSP Level 3 makes 'self' match ws: and wss: on the page's own host and
    # port; Chromium, Firefox and WebKit (Safari 16 and later) follow it. Older
    # Safari refuses the socket, and the realtime client then polls instead.
    (
        b"content-security-policy",
        b"default-src 'self'; script-src 'self' 'unsafe-eval' 'unsafe-inline';"
        b" style-src 'self' 'unsafe-inline';"
        b" img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'",
    ),
]


# ---------------------------------------------------------------------------
# CSRF Protection (Double-Submit Cookie)
# ---------------------------------------------------------------------------

_CSRF_COOKIE = "csrf_token"
_CSRF_HEADER = b"x-csrf-token"
# ``request.state`` key holding the CSRF token this response carries: the valid
# cookie the browser sent, or the fresh one the middleware is about to set.
# Templates read it (``csrf_token()``) to render the token into HTML forms, so a
# form works on the very first page view, before the cookie exists in the browser.
CSRF_STATE_KEY = "csrf_token"
# Cookies that authenticate a browser. The refresh cookie counts: on its own it
# signs the browser in through the silent refresh, so a request carrying only
# that cookie is as forgeable as one carrying the access cookie.
_SESSION_COOKIES = ("access_token=", "refresh_token=")
_CSRF_MUTATING_METHODS = frozenset({b"POST", b"PATCH", b"PUT", b"DELETE"})
# Exact paths exempt from CSRF validation, listed without the stealth prefix
# (it is prepended at startup) and matched with or without the trailing slash.
#
# An exemption is a property of one endpoint, never of a path prefix: each entry
# below is safe for a reason of its own, and a route added under /api/v1/auth/
# later is protected until somebody decides otherwise and adds it here. The
# contract test in tests/integration/test_csrf_auth_routes.py fails when an
# entry stops matching a route.
_CSRF_EXEMPT_PATHS = (
    # Pre-auth: the credentials in the body are the proof. A browser can still
    # carry a stale access_token cookie from an earlier session.
    "/api/v1/auth/login/",
    # Authenticated by the refresh token itself, not by the access cookie, and
    # it must work once the access token has expired. A forged call can only
    # rotate the victim's own tokens; the response is unreadable cross-origin.
    "/api/v1/auth/refresh/",
    # Pre-auth: acts on the email address in the body, uses no session.
    "/api/v1/auth/forgot-password/",
    # Pre-auth: the single-use token from the reset email is the proof.
    "/api/v1/auth/reset-password/",
)
# Anchored regular expressions for exempt endpoints whose path carries a
# parameter, listed without the stealth prefix. Each one must match exactly one
# route and nothing next to it; the contract test checks both. Matched against
# the whole path, with or without the trailing slash.
_CSRF_EXEMPT_PATTERNS = (
    # SSO back-channel logout: called server to server by the IdP, never with
    # a session; the signed, single-use logout token in the body is the proof.
    # The slug part is the provider slug rule (specivo.models.sso.SLUG_PATTERN).
    r"/auth/oidc/[a-z0-9-]{2,40}/backchannel-logout/",
    # Repository webhooks: called server to server by the forge, never with a
    # session; the HMAC signature or token over the raw body is the proof.
    # The id part is the integration's public UUID in canonical lower-case form.
    r"/hooks/(?:github|gitlab|gitea|forgejo)/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/",
)
# Mount points whose whole subtree is exempt. Only for sub-apps that never
# accept cookie authentication.
_CSRF_EXEMPT_MOUNTS = (
    # The MCP sub-app authenticates with Bearer API keys only and refuses any
    # request without one (401), so it is not reachable with a session cookie.
    "/mcp/",
)


class CSRFMiddleware:
    """Double-submit cookie CSRF protection.

    On every response to a GET request, sets a non-HttpOnly ``csrf_token``
    cookie with a signed random token (readable by JavaScript).

    On mutating requests (POST/PATCH/PUT/DELETE), validates that the
    ``X-CSRF-Token`` request header matches the ``csrf_token`` cookie and
    that the token signature is valid.

    Exempt from validation:
    - Requests with an ``Authorization: Bearer ...`` header (JWT or API key
      auth, which never reads the session cookie)
    - The exact paths in ``_CSRF_EXEMPT_PATHS`` (login, token refresh,
      password-reset request and confirm)
    - Paths matching an anchored pattern in ``_CSRF_EXEMPT_PATTERNS`` (SSO
      back-channel logout, repository webhooks)
    - Everything under the mount points in ``_CSRF_EXEMPT_MOUNTS`` (MCP)

    Every other mutating route needs the token when the request carries the
    ``access_token`` or ``refresh_token`` cookie, including any route added
    under ``/api/v1/auth/``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        from specivo.core.config import get_settings

        settings = get_settings()
        self._secret = hmac.new(
            settings.secret_key.encode(),
            b"csrf-middleware-v1",
            hashlib.sha256,
        ).digest()
        from specivo.core.app_url import base_path

        sp = base_path(settings)
        self._exempt_paths = frozenset(sp + p for p in _CSRF_EXEMPT_PATHS)
        self._exempt_mounts = tuple(sp + m for m in _CSRF_EXEMPT_MOUNTS)
        # Trailing slash optional, like the exact paths; fullmatch anchors both ends.
        self._exempt_patterns = tuple(re.compile(re.escape(sp) + p + "?") for p in _CSRF_EXEMPT_PATTERNS)

    def _is_exempt_path(self, path: str) -> bool:
        """Return True if *path* is one of the exempt endpoints, patterns or mounts."""
        if path.rstrip("/") + "/" in self._exempt_paths:
            return True
        if any(p.fullmatch(path) for p in self._exempt_patterns):
            return True
        return any(path.startswith(m) for m in self._exempt_mounts)

    def _generate_token(self) -> str:
        nonce = secrets.token_hex(16)
        sig = hmac.new(self._secret, nonce.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{nonce}.{sig}"

    def _validate_token(self, token: str) -> bool:
        parts = token.split(".", 1)
        if len(parts) != 2:
            return False
        nonce, sig = parts
        expected = hmac.new(self._secret, nonce.encode(), hashlib.sha256).hexdigest()[:32]
        return hmac.compare_digest(sig, expected)

    def _needs_csrf(self, path: str, headers: dict[bytes, bytes]) -> bool:
        """Return True if this request requires CSRF validation."""
        # A Bearer token (JWT or API key) is the only auth that ignores the
        # session cookie (security.authenticate_request), so only it is not
        # CSRF-vulnerable. Any other Authorization scheme, or an X-API-Key
        # header (not an auth method here), falls back to the cookie and is
        # checked like any cookie request.
        if headers.get(b"authorization", b"").startswith(b"Bearer "):
            return False
        # Exempt endpoints (pre-auth auth routes) and mounts (MCP)
        if self._is_exempt_path(path):
            return False
        # No session cookie present — let the auth layer handle the 401
        cookie_header = headers.get(b"cookie", b"").decode("latin-1")
        return any(name in cookie_header for name in _SESSION_COOKIES)

    @staticmethod
    def _get_cookie_token(headers: dict[bytes, bytes]) -> str:
        cookie_header = headers.get(b"cookie", b"").decode("latin-1")
        for part in cookie_header.split(";"):
            part = part.strip()
            if part.startswith(f"{_CSRF_COOKIE}="):
                return part.split("=", 1)[1].strip()
        return ""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").encode()
        path = scope.get("path", "")
        req_headers = dict(scope.get("headers", []))
        is_mutating = method in _CSRF_MUTATING_METHODS

        # --- Validation on mutating requests ---
        if is_mutating and self._needs_csrf(path, req_headers):
            cookie_token = self._get_cookie_token(req_headers)
            # Accept token from header (fetch/HTMX) or form body (HTML forms)
            header_token = req_headers.get(_CSRF_HEADER, b"").decode("latin-1")
            if not header_token:
                header_token, receive = await self._extract_form_token(receive, req_headers)

            if (
                not cookie_token
                or not header_token
                or not hmac.compare_digest(cookie_token, header_token)
                or not self._validate_token(cookie_token)
            ):
                await self._reject(send)
                return

        # --- Set cookie on GET responses if missing/invalid ---
        existing = self._get_cookie_token(req_headers)
        existing_valid = bool(existing) and self._validate_token(existing)
        need_cookie = not is_mutating and not existing_valid

        if not need_cookie:
            if existing_valid:
                scope.setdefault("state", {})[CSRF_STATE_KEY] = existing
            await self.app(scope, receive, send)
            return

        token = self._generate_token()
        scope.setdefault("state", {})[CSRF_STATE_KEY] = token

        async def send_with_csrf_cookie(message: Message) -> None:
            if message["type"] == "http.response.start":
                resp_headers = list(message.get("headers", []))
                from specivo.core.config import get_settings

                settings = get_settings()
                secure = "" if getattr(settings, "debug", False) else "; Secure"
                cookie_val = f"{_CSRF_COOKIE}={token}; Path=/; SameSite=Lax{secure}"
                resp_headers.append((b"set-cookie", cookie_val.encode()))
                message["headers"] = resp_headers
            await send(message)

        await self.app(scope, receive, send_with_csrf_cookie)

    @staticmethod
    async def _extract_form_token(receive: Receive, headers: dict[bytes, bytes]) -> tuple[str, Receive]:
        """Try to extract csrf_token from a form body (URL-encoded or multipart).

        Returns the token (or empty string) and a new receive callable
        that replays the already-consumed body bytes.
        """
        content_type = headers.get(b"content-type", b"").decode("latin-1")
        is_urlencoded = "application/x-www-form-urlencoded" in content_type
        is_multipart = "multipart/form-data" in content_type
        if not is_urlencoded and not is_multipart:
            return "", receive

        # Buffer the body
        body_parts: list[bytes] = []
        while True:
            message = await receive()
            body_parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                break

        body = b"".join(body_parts)
        token = ""

        if is_urlencoded:
            from urllib.parse import parse_qs

            parsed = parse_qs(body.decode("utf-8", errors="replace"))
            values = parsed.get("csrf_token", [])
            if values:
                token = values[0]
        elif is_multipart:
            # Quick extraction: find csrf_token field without full multipart parsing
            marker = b'name="csrf_token"'
            idx = body.find(marker)
            if idx != -1:
                # Value follows after \r\n\r\n
                start = body.find(b"\r\n\r\n", idx)
                if start != -1:
                    start += 4
                    end = body.find(b"\r\n", start)
                    if end != -1:
                        token = body[start:end].decode("utf-8", errors="replace").strip()

        # Create a replay receive that yields the buffered body
        replayed = False

        async def replay_receive() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        return token, replay_receive

    @staticmethod
    async def _reject(send: Send) -> None:
        import json as _json

        body = _json.dumps({"detail": "CSRF validation failed"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class RateLimitHeaderMiddleware:
    """Inject rate limit headers stored on ``request.state`` into every response.

    The rate limit dependency stores headers on ``scope["state"]["rate_limit_headers"]``
    but endpoints that return their own ``Response`` (e.g. ``JSONResponse``) discard
    the injected ``Response`` object and its headers. This middleware copies the
    headers at the ASGI level so they always reach the client.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_rate_limit_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                state = scope.get("state", {})
                rl_headers: dict[str, str] | None = state.get("rate_limit_headers")
                if rl_headers:
                    resp_headers = list(message.get("headers", []))
                    # Collect existing header names to avoid duplicates
                    existing = {h[0].lower() for h in resp_headers}
                    for name, value in rl_headers.items():
                        if name.lower().encode() not in existing:
                            resp_headers.append((name.lower().encode(), value.encode()))
                    message["headers"] = resp_headers
            await send(message)

        await self.app(scope, receive, send_with_rate_limit_headers)


# ---------------------------------------------------------------------------
# Anonymous response headers
# ---------------------------------------------------------------------------

# The scope-state flag ``specivo.core.security.get_reader`` sets when it
# resolves a request to the anonymous principal.
ANONYMOUS_READER_STATE_KEY = "anonymous_reader"

# What an anonymous response must be keyed on if anything caches it: the two
# headers that decide which principal the request resolved to.
_ANONYMOUS_VARY = ("Cookie", "Authorization")


def _with_anonymous_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    """Return *headers* with ``Cache-Control: no-store`` and a merged ``Vary``.

    Any ``Vary`` already on the response — ``Origin``, from CORS — is kept and
    extended rather than replaced, so adding the anonymous fields cannot
    quietly break another cache key.
    """
    vary: list[str] = []
    out: list[tuple[bytes, bytes]] = []
    for name, value in headers:
        lowered = name.lower()
        if lowered == b"vary":
            vary.extend(part.strip() for part in value.decode("latin-1").split(",") if part.strip())
            continue
        if lowered == b"cache-control":
            continue
        out.append((name, value))

    for field in _ANONYMOUS_VARY:
        if not any(existing.lower() == field.lower() for existing in vary):
            vary.append(field)

    out.append((b"cache-control", b"no-store"))
    out.append((b"vary", ", ".join(vary).encode("latin-1")))
    return out


class AnonymousResponseHeadersMiddleware:
    """Keep anonymous responses out of shared caches.

    A response served to a visitor without an account looks cacheable in a way
    an authenticated one does not, and a shared cache that stored one could
    hand it to somebody else — or hand a signed-in user's response to an
    anonymous visitor. Responses flagged by ``get_reader`` therefore carry
    ``Cache-Control: no-store`` and a ``Vary`` naming the headers that decide
    who the caller is.

    ``X-Robots-Tag`` is not set here: ``RequestIDMiddleware`` decides it for
    every response with :func:`robots_tag_for`. ``no-store`` and ``Vary`` do
    not keep a page out of search engines; only that header does.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_anonymous_headers(message: Message) -> None:
            if message["type"] == "http.response.start" and scope.get("state", {}).get(ANONYMOUS_READER_STATE_KEY):
                message["headers"] = _with_anonymous_headers(list(message.get("headers", [])))
            await send(message)

        await self.app(scope, receive, send_with_anonymous_headers)


# ---------------------------------------------------------------------------
# Search engine directives (X-Robots-Tag)
# ---------------------------------------------------------------------------

# The scope-state key where ``specivo.web.deps.get_web_reader`` leaves the
# robots directive for a page it served to the anonymous principal while
# search engine indexing applies. Nothing else sets it.
ROBOTS_STATE_KEY = "robots_tag"

# Every response that is not an indexable public page: sign-in, errors,
# redirects, admin, the API, MCP, anything served to a signed-in user, and any
# project that is not open to anonymous visitors.
ROBOTS_NOINDEX = "noindex, nofollow, noarchive"
# A page anonymous visitors can read, with indexing on. ``noarchive`` stays:
# a cached copy would outlive the page being made private.
ROBOTS_INDEX = "noarchive"
# A readable page with an open-ended URL space (search results, any page with
# a query string): not indexed, but its links may be followed.
ROBOTS_NOINDEX_FOLLOW = "noindex, follow, noarchive"

_RELAXED_ROBOTS = frozenset({ROBOTS_INDEX, ROBOTS_NOINDEX_FOLLOW})


def robots_tag_for(scope: Scope, status: int) -> bytes:
    """Return the ``X-Robots-Tag`` value for a response with *status* to the request in *scope*.

    ``noindex, nofollow, noarchive`` unless all of these hold: the request was
    served to the anonymous principal (``ANONYMOUS_READER_STATE_KEY``), the
    page marked itself for search engines (``ROBOTS_STATE_KEY``), and the
    response is a 200. A refusal, a redirect or an error is never indexable,
    whatever was marked before it was produced.
    """
    state = scope.get("state") or {}
    tag = state.get(ROBOTS_STATE_KEY)
    if status == 200 and tag in _RELAXED_ROBOTS and state.get(ANONYMOUS_READER_STATE_KEY) is True:
        return str(tag).encode("latin-1")
    return ROBOTS_NOINDEX.encode("latin-1")


_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


class RequestIDMiddleware:
    """Attach a unique request ID and security headers to every HTTP response.

    If the client sends an ``X-Request-ID`` of 1-64 letters, digits, ``.``,
    ``_`` or ``-``, that value is reused; otherwise a UUID4 is generated.
    The ID is stored on ``scope["state"]["request_id"]`` and echoed back via
    the ``X-Request-ID`` response header.

    Security headers (``X-Content-Type-Options``, ``X-Frame-Options``, etc.)
    are appended to every response to harden the API against common web
    vulnerabilities, and so is ``X-Robots-Tag``, decided per response by
    :func:`robots_tag_for`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # Extract request ID from incoming headers or generate one
        headers = dict(scope.get("headers", []))
        # A client's ID is echoed and logged, so only a short, plain one is
        # kept; anything else gets a fresh ID.
        sent = (headers.get(b"x-request-id") or b"").decode("latin-1")
        request_id = sent if _REQUEST_ID_RE.fullmatch(sent) else str(uuid.uuid4())

        # Store in scope state (accessible via request.state.request_id)
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                resp_headers = list(message.get("headers", []))
                resp_headers.append((b"x-request-id", request_id.encode()))
                resp_headers.extend(_SECURITY_HEADERS)
                resp_headers.append((b"x-robots-tag", robots_tag_for(scope, int(message.get("status", 200)))))
                message["headers"] = resp_headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


class ApiKeyScopeMiddleware:
    """Give each request a fresh API key project limit and acting principal, and drop them afterwards.

    Authentication sets the limit of a project-limited key for the rest of
    the request (``specivo.services.api_key_scope``); this middleware starts
    every HTTP request and WebSocket connection without one and restores the
    previous value when it ends, so a limit never leaks into whatever runs
    next in the same task.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        from specivo.services import acting_principal
        from specivo.services.api_key_scope import end_scope_context, start_scope_context

        token = start_scope_context()
        principal_token = acting_principal.start_context()
        try:
            await self.app(scope, receive, send)
        finally:
            acting_principal.end_context(principal_token)
            end_scope_context(token)


class MarkdownRenderBudgetMiddleware:
    """Give each HTTP request its own budget of CPU time for rendering Markdown.

    Every Markdown field rendered while handling the request (a description,
    each comment, each history entry) draws on the same budget, so a page of
    many fields cannot multiply the per-field limit. See
    ``specivo.services.markdown_budget``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from specivo.services.markdown_budget import end_request_budget, start_request_budget

        token = start_request_budget()
        try:
            await self.app(scope, receive, send)
        finally:
            end_request_budget(token)


class LocaleMiddleware:
    """Set the active locale for each request based on user preference, cookie, or Accept-Language.

    Resolution order:
    1. Authenticated user's language preference (if available).
    2. ``specivo_lang`` cookie.
    3. ``Accept-Language`` header (best match against available languages).
    4. ``settings.default_language`` fallback.

    Activates the locale before the request and deactivates after.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from specivo.core.config import get_settings
        from specivo.core.i18n import activate, deactivate

        settings = get_settings()
        locale = self._detect_locale(scope, settings)

        activate(locale)
        try:
            await self.app(scope, receive, send)
        finally:
            deactivate()

    def _detect_locale(self, scope: Scope, settings: object) -> str:
        """Determine the best locale for this request."""
        from specivo.core.runtime_settings import get_default_language_override

        available: list[str] = getattr(settings, "available_languages", ["en"])
        # The admin workspace override (DB-backed) wins over the config default.
        default = get_default_language_override() or str(getattr(settings, "default_language", "en"))
        headers: dict[bytes, bytes] = dict(scope.get("headers", []))

        # 1. Check specivo_lang cookie
        cookie_header = headers.get(b"cookie", b"").decode("latin-1")
        if cookie_header:
            for part in cookie_header.split(";"):
                part = part.strip()
                if part.startswith("specivo_lang="):
                    lang = part.split("=", 1)[1].strip()
                    if lang in available:
                        return lang

        # 2. Parse Accept-Language header
        accept_lang = headers.get(b"accept-language", b"").decode("latin-1")
        if accept_lang:
            best = self._parse_accept_language(accept_lang, available)
            if best:
                return best

        # Guard against a stale/invalid default leaking through.
        return default if default in available else "en"

    @staticmethod
    def _parse_accept_language(header: str, available: list[str]) -> str | None:
        """Parse Accept-Language header and return the best match."""
        # Simple parser: split by comma, extract lang and quality
        candidates: list[tuple[float, str]] = []
        for part in header.split(","):
            part = part.strip()
            if not part:
                continue
            if ";q=" in part:
                lang, q_str = part.split(";q=", 1)
                try:
                    q = float(q_str.strip())
                except ValueError:
                    q = 0.0
            else:
                lang = part
                q = 1.0
            lang = lang.strip().lower()
            candidates.append((q, lang))

        # Sort by quality descending
        candidates.sort(key=lambda x: x[0], reverse=True)

        for _, lang in candidates:
            # Exact match
            if lang in available:
                return lang
            # Language prefix match (e.g. "en-us" -> "en")
            prefix = lang.split("-")[0]
            if prefix in available:
                return prefix

        return None


class AuditBatchMiddleware:
    """Collect audit events during a request and flush them in a single batch INSERT.

    On request start, initialises ``scope["state"]["audit_events"]`` as an empty list.
    Endpoint code (via SecurityAuditService) appends event dicts to this list instead
    of issuing individual INSERTs.

    After the response is produced, the middleware flushes all collected events in a
    single DB round-trip in a session of its own (from the ``get_db`` dependency, so a
    test's override applies).

    Throttled events (``specivo.services.audit_throttle``) are held back apart
    and decided only then, so the request asks Valkey nothing for them.

    Errors during flush are logged as warnings but never fail the response.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        from specivo.services.security_audit_service import bind_audit_context, release_audit_context

        # Initialise the per-request audit event buffer. The same list is bound
        # to the context, so code without the request (record_event) fills it too.
        state = scope.setdefault("state", {})
        buffer: list[dict] = []
        state["audit_events"] = buffer
        user_agent = dict(scope.get("headers") or []).get(b"user-agent", b"").decode("latin-1") or None
        token = bind_audit_context(
            buffer,
            ip_address=client_ip_from_scope(scope),
            user_agent=user_agent,
            state=state,
            hold_throttled=True,
        )
        try:
            await self.app(scope, receive, send)
        except Exception:
            # A request that fails past the exception handlers keeps its audit trail (a refusal
            # held back before a 500 included). Cancellation is not an Exception: nothing runs then.
            await self._finish(scope, buffer, release_audit_context(token))
            raise
        except BaseException:
            release_audit_context(token)
            raise
        await self._finish(scope, buffer, release_audit_context(token))

    async def _finish(self, scope: Scope, buffer: list[dict], held: list[HeldEvent]) -> None:
        """Decide the held throttled events (``specivo.services.audit_throttle``), then write the buffer.

        Then the throttle drops the claims of the admitted events, or gets their counts back when the write failed.
        """
        from specivo.services import audit_throttle

        admitted = await audit_throttle.admit_held(held) if held else []
        buffer.extend(admission.row for admission in admitted)
        events = scope["state"].get("audit_events", [])
        stored = not events or await self._flush_events(events, scope.get("app"))
        await audit_throttle.settle(admitted, stored=stored)

    async def _flush_events(self, events: list[dict], app: object = None) -> bool:
        """Batch INSERT all collected audit events in a session of their own.

        The session comes from the ``get_db`` dependency, honouring the app's
        ``dependency_overrides`` like every endpoint does: in production a new
        session that commits on its own (so the events survive a request whose
        transaction rolled back), in tests a session on the test's rolled-back
        connection (so the rows stay inside the test). False when the write failed.
        """
        try:
            from contextlib import asynccontextmanager

            from specivo.core.database import get_db
            from specivo.services.security_audit_service import bounded_log

            overrides = getattr(app, "dependency_overrides", None) or {}
            provider = overrides.get(get_db, get_db)
            async with asynccontextmanager(provider)() as session:
                session.add_all(bounded_log(event_data) for event_data in events)
        except Exception:
            logger.warning("Batch audit flush failed", exc_info=True)
            return False
        return True


class TokenRefreshMiddleware:
    """Set auth cookies when a silent token refresh occurred during the request.

    ``get_current_user_optional()`` in the web layer stores new tokens on
    ``scope["state"]["refreshed_tokens"]`` when it transparently rotates an
    expired access token using the refresh token cookie.  This middleware
    intercepts the ``http.response.start`` message and appends ``Set-Cookie``
    headers for both ``access_token`` and ``refresh_token``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_refresh_cookies(message: Message) -> None:
            if message["type"] == "http.response.start":
                state = scope.get("state", {})
                tokens: dict[str, Any] | None = state.get("refreshed_tokens")
                if tokens:
                    from specivo.core.config import get_settings

                    settings = get_settings()
                    resp_headers = list(message.get("headers", []))
                    resp_headers.extend(
                        _build_auth_cookie_headers(
                            access_token=tokens["access_token"],
                            refresh_token=tokens["refresh_token"],
                            settings=settings,
                            remember=bool(tokens.get("remember", True)),
                        )
                    )
                    message["headers"] = resp_headers
            await send(message)

        await self.app(scope, receive, send_with_refresh_cookies)


def _build_auth_cookie_headers(
    access_token: str,
    refresh_token: str,
    settings: object,
    *,
    remember: bool = True,
) -> list[tuple[bytes, bytes]]:
    """Build raw ``Set-Cookie`` header tuples for the auth cookies.

    Mirrors the cookie attributes in ``specivo.core.auth_cookies.set_auth_cookies``
    but produces raw ASGI header tuples for use in middleware.

    When *remember* is ``False``, ``Max-Age`` is omitted so the browser
    treats the cookies as session cookies.
    """
    debug = getattr(settings, "debug", False)
    secure_flag = "" if debug else "; Secure"

    max_age_access = ""
    max_age_refresh = ""
    if remember:
        access_max_age = getattr(settings, "access_token_expire_minutes", 15) * 60
        refresh_max_age = getattr(settings, "refresh_token_expire_days", 30) * 86400
        max_age_access = f"; Max-Age={access_max_age}"
        max_age_refresh = f"; Max-Age={refresh_max_age}"

    access_cookie = f"access_token={access_token}; HttpOnly; SameSite=Lax; Path=/{max_age_access}{secure_flag}"
    refresh_cookie = f"refresh_token={refresh_token}; HttpOnly; SameSite=Lax; Path=/{max_age_refresh}{secure_flag}"
    return [
        (b"set-cookie", access_cookie.encode()),
        (b"set-cookie", refresh_cookie.encode()),
    ]


# ---------------------------------------------------------------------------
# SQL Debug Profiler (active only when settings.debug=True)
# ---------------------------------------------------------------------------

_sql_debug_logger = logging.getLogger("sql_debug")


#: Queries of one request kept with their text (the first ones). Later ones are only counted and
#: timed: a request that runs thousands of queries must not hold them all, and an MCP session
#: or a background task started inside a request keeps that request's list for its whole life.
SQL_DEBUG_MAX_QUERIES = 200
#: Characters of a query's text kept (the log line shows as many).
SQL_DEBUG_MAX_SQL_CHARS = 200


@dataclasses.dataclass(slots=True)
class _QueryRecord:
    sql: str
    duration_ms: float = 0.0


class _QueryLog(list[_QueryRecord]):
    """The first :data:`SQL_DEBUG_MAX_QUERIES` queries of one request, and the count and time of all of them."""

    def __init__(self) -> None:
        super().__init__()
        self.total = 0
        self.total_ms = 0.0

    def started(self, statement: str) -> int | None:
        """Count a query; returns the index of its record, or ``None`` when it is not kept."""
        self.total += 1
        if len(self) >= SQL_DEBUG_MAX_QUERIES:
            return None
        self.append(_QueryRecord(sql=statement[:SQL_DEBUG_MAX_SQL_CHARS]))
        return len(self) - 1

    def finished(self, index: int | None, duration_ms: float) -> None:
        self.total_ms += duration_ms
        if index is not None:
            self[index].duration_ms = duration_ms


_sql_debug_queries: contextvars.ContextVar[_QueryLog | None] = contextvars.ContextVar(
    "_sql_debug_queries", default=None
)


def install_sql_debug_hooks(engine: object) -> None:
    """Attach before/after cursor-execute listeners for per-request SQL profiling.

    *engine* must be a :class:`~sqlalchemy.ext.asyncio.AsyncEngine`.  The hooks
    are installed on its underlying ``sync_engine`` so they fire inside the
    thread that actually executes the DBAPI call.
    """
    from sqlalchemy import event as _event

    sync_engine = engine.sync_engine  # type: ignore[attr-defined]

    # The start of each statement is kept on its own execution context: tasks of one request that
    # run queries at once share the request's log, and must not time each other's statements.
    @_event.listens_for(sync_engine, "before_cursor_execute")
    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        queries = _sql_debug_queries.get()
        if queries is not None and context is not None:
            context._sql_debug = (queries, queries.started(statement), time.perf_counter())

    @_event.listens_for(sync_engine, "after_cursor_execute")
    def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        started = getattr(context, "_sql_debug", None)
        if started is not None:
            queries, index, start = started
            queries.finished(index, (time.perf_counter() - start) * 1000.0)
            context._sql_debug = None


class SQLDebugMiddleware:
    """Per-request SQL query profiler that adds debug headers and logs query details.

    Only useful when ``settings.debug=True``; the middleware itself does not
    check the flag — the caller decides whether to register it.

    Headers injected into every response:

    * ``X-SQL-Query-Count`` — number of SQL statements executed.
    * ``X-SQL-Time-Ms`` — cumulative SQL wall-clock time in milliseconds.
    * ``X-Request-Time-Ms`` — total request wall-clock time in milliseconds.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        queries = _QueryLog()
        token = _sql_debug_queries.set(queries)
        request_start = time.perf_counter()

        # Expose to templates via request.state.sql_debug
        scope.setdefault("state", {})
        scope["state"]["sql_debug_queries"] = queries
        scope["state"]["sql_debug_start"] = request_start

        try:

            async def send_with_debug_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    request_ms = (time.perf_counter() - request_start) * 1000.0
                    resp_headers = list(message.get("headers", []))
                    resp_headers.append((b"x-sql-query-count", str(queries.total).encode()))
                    resp_headers.append((b"x-sql-time-ms", f"{queries.total_ms:.1f}".encode()))
                    resp_headers.append((b"x-request-time-ms", f"{request_ms:.1f}".encode()))
                    message["headers"] = resp_headers
                await send(message)

            await self.app(scope, receive, send_with_debug_headers)

            # Log query summary (only when queries were actually executed)
            if queries.total:
                request_ms = (time.perf_counter() - request_start) * 1000.0
                method = scope.get("method", "?")
                path = scope.get("path", "?")

                lines = [
                    f"{method} {path}",
                    f"Queries: {queries.total} | Total: {request_ms:.1f}ms | SQL: {queries.total_ms:.1f}ms",
                ]
                for idx, q in enumerate(queries, 1):
                    lines.append(f"  [{idx}] {q.duration_ms:.1f}ms  {q.sql}")
                if queries.total > len(queries):
                    lines.append(f"  ... {queries.total - len(queries)} more not kept")
                _sql_debug_logger.debug("\n".join(lines))
        finally:
            _sql_debug_queries.reset(token)
