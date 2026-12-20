"""Mount MCP server as HTTP endpoints inside the FastAPI application.

Provides two transports:

- **Streamable HTTP** at ``{prefix}/`` -- modern MCP transport (spec 2025-03-26).
  Stateful, with sessions persisted to Redis so they survive idle reaping,
  dropped client streams and api restarts (see
  ``PersistentStreamableHTTPSessionManager``).  Auth is re-validated on every
  request by Starlette middleware, and again inside each tool call by
  ``authenticate_mcp_tool``.

- **SSE** at ``{prefix}/sse`` -- legacy transport for older MCP clients.
  Long-lived GET connection + POST messages.  Auth middleware validates
  each HTTP request; tool-level auth re-checks the key on every tool call.
  Each GET is a new session; it is served already initialized so a client
  that reconnects its stream keeps working without a second handshake.

Both transports use ``Bearer spv_...`` API key authentication, checked
against the DB before a request body is read (``SpvTokenVerifier``), and both
refuse a request body over ``MCP_MAX_BODY_BYTES`` with 413
(``specivo.mcp.body_limit``).
"""

from __future__ import annotations

import logging

import anyio
from fastapi import FastAPI
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import (
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import (
    StreamableHTTPASGIApp,
    StreamableHTTPSessionManager,
)
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route, request_response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from specivo.core.config import get_settings
from specivo.core.request_state import forget_request_state
from specivo.mcp.auth import SpvTokenVerifier, mcp_raw_key_var, resolve_key_owner
from specivo.mcp.body_limit import BodyLimit
from specivo.mcp.persistent_session_manager import (
    PersistentStreamableHTTPSessionManager,
    serve_initialized_connection,
)
from specivo.mcp.server import mcp
from specivo.mcp.stream_key_watch import KeyCheck, close_when_key_unusable, key_usable
from specivo.mcp.toolsets import TOOLSETS_PARAM, UnknownToolsetError, format_toolsets, parse_toolsets

logger = logging.getLogger(__name__)


class _StripWWWAuthenticate:
    """ASGI wrapper that strips WWW-Authenticate: Bearer headers from 401 responses.

    Claude Code's MCP SDK interprets this header as a signal to discover
    OAuth metadata at /.well-known/oauth-authorization-server, /register,
    etc.  When the server uses simple Bearer token auth (not OAuth),
    returning this header causes the client to fail discovery instead
    of using its configured token.

    Stripping the header lets the client fall back to sending its
    preconfigured Authorization: Bearer header on the next request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_filtered(message: Message) -> None:
            if message["type"] == "http.response.start" and message.get("status") == 401:
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"www-authenticate"]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_filtered)


_ENDPOINT_EVENT = b"event: endpoint"
_SESSION_ID_QUERY = b"?session_id="


def _with_toolsets_in_endpoint(send: Send, toolsets: str) -> Send:
    """Wrap an SSE stream's ``send`` so the announced message endpoint carries ``toolsets``.

    The SDK's transport announces ``<path>?session_id=<hex>`` in the stream's
    first ``endpoint`` event; this rewrites it to
    ``<path>?toolsets=<toolsets>&session_id=<hex>``. The post handler reads
    only ``session_id``, and every message post then names the toolsets of
    its stream, like a Streamable HTTP request. Only that one event changes.
    """
    marker = _SESSION_ID_QUERY
    replacement = b"?" + f"{TOOLSETS_PARAM}={toolsets}".encode() + b"&session_id="
    pending = True

    async def send_with_toolsets(message: Message) -> None:
        nonlocal pending
        if pending and message["type"] == "http.response.body":
            body = message.get("body", b"")
            if _ENDPOINT_EVENT in body and marker in body:
                message = {**message, "body": body.replace(marker, replacement, 1)}
                pending = False
        await send(message)

    return send_with_toolsets


def _stream_key_check(*, touch: bool = True) -> KeyCheck:
    """A fresh check of the key the transport's key check stashed for this request (no cache)."""
    raw_key = mcp_raw_key_var.get()

    async def check() -> tuple[int, int] | None:
        return await resolve_key_owner(raw_key, touch=touch) if raw_key else None

    return check


def _stream_unauthorized() -> Response:
    """The 401 of a stream whose key is no longer usable: the transport's own answer to an invalid key."""
    return JSONResponse(
        {"error": "invalid_token", "error_description": "Authentication required"},
        status_code=401,
    )


_session_manager: StreamableHTTPSessionManager | None = None


async def _default_store_provider():
    """Lazy provider for the Redis-backed session store.

    Imports inside the body to avoid pulling redis at module-import time,
    and so that tests can swap the session store singleton without touching
    this module.
    """
    from specivo.mcp.session_store import get_mcp_session_store

    try:
        return await get_mcp_session_store()
    except Exception:
        logger.warning(
            "Unable to construct Redis-backed MCP session store; sessions will not survive api restarts",
            exc_info=True,
        )
        return None


def get_mcp_session_manager() -> StreamableHTTPSessionManager | None:
    """Return the session manager created by ``mount_mcp``.

    Used by the main app lifespan to start / stop the manager.
    """
    return _session_manager


def mount_mcp(app: FastAPI, *, prefix: str = "/mcp") -> None:
    """Mount MCP Streamable HTTP and SSE transports into *app*.

    Call this from ``create_app()`` **before** the web router (which has
    catch-all paths) but **after** the API router.

    The ``StreamableHTTPSessionManager`` requires a running lifespan
    context.  Since FastAPI does not propagate sub-app lifespans,
    the caller must wire ``get_mcp_session_manager().run()`` into the
    main app lifespan.
    """
    global _session_manager

    token_verifier = SpvTokenVerifier()

    # ------------------------------------------------------------------
    # Streamable HTTP  (primary transport at {prefix}/)
    # ------------------------------------------------------------------

    # Stateful, with Redis-backed session continuity. See
    # ``PersistentStreamableHTTPSessionManager`` for the rehydration design
    # — this is how a Claude Code client that was talking to the server
    # before an api restart gets to keep using the same Mcp-Session-Id
    # without a client-side reconnect.
    _session_manager = PersistentStreamableHTTPSessionManager(
        app=mcp._lowlevel_server,
        event_store=None,
        json_response=False,
        stateless=False,
        # Only frees memory: an idle session reaped here is rebuilt from Redis
        # on its next request until ``mcp_session_ttl_seconds`` runs out.
        session_idle_timeout=get_settings().mcp_session_idle_timeout_seconds,
        store_provider=_default_store_provider,
        owner_resolver=resolve_key_owner,
    )

    streamable_asgi = StreamableHTTPASGIApp(_session_manager)

    # Wrap with RequireAuthMiddleware so unauthenticated requests get
    # a proper 401 before reaching the MCP handler.
    authed_streamable = _StripWWWAuthenticate(RequireAuthMiddleware(streamable_asgi, required_scopes=[]))

    streamable_app = Starlette(
        routes=[Route("/", endpoint=authed_streamable)],
        middleware=[
            Middleware(
                AuthenticationMiddleware,
                backend=BearerAuthBackend(token_verifier),
            ),
            Middleware(AuthContextMiddleware),
        ],
    )

    # ------------------------------------------------------------------
    # SSE  (legacy transport at {prefix}/sse)
    # ------------------------------------------------------------------

    # The endpoint path is the absolute URL the client will POST to.
    # SseServerTransport computes it from root_path + endpoint at runtime,
    # but we pass a path relative to the SSE sub-app mount.
    sse_transport = SseServerTransport("/messages/")

    server = mcp._lowlevel_server

    async def handle_sse(request: Request) -> Response:
        # The stream's URL may choose toolsets. Its message posts go to the
        # endpoint the transport announces, so the choice is carried into that
        # endpoint's query string, where ToolsetMiddleware reads it.
        toolsets_value = request.query_params.get(TOOLSETS_PARAM)
        try:
            toolsets = parse_toolsets(toolsets_value)
        except UnknownToolsetError as exc:
            return JSONResponse(
                {"errors": [{"code": "unknown_toolset", "message": str(exc), "field": TOOLSETS_PARAM}]},
                status_code=400,
            )
        send = request._send
        if toolsets_value is not None and toolsets_value.strip():
            send = _with_toolsets_in_endpoint(send, format_toolsets(toolsets))
        return await _serve_sse(request, send)

    async def _serve_sse(request: Request, send: Send) -> Response:
        # The transport's key check may have passed the key from its short cache: a stream
        # has no tool call to check it again, so it is checked afresh before the stream
        # opens, and again while it stays open (``specivo.mcp.stream_key_watch``).
        if not await key_usable(_stream_key_check()):
            return _stream_unauthorized()
        # The SDK mints a new session id on every GET. A client whose stream
        # dropped reconnects, adopts the new endpoint and goes on sending
        # requests without repeating ``initialize`` (its protocol layer is
        # still initialized). Serve each stream with the request gate already
        # open, as for a rehydrated Streamable HTTP session; otherwise every
        # call after a reconnect is refused with -32602. A client that does
        # send ``initialize`` gets the normal handshake.
        async with (
            sse_transport.connect_sse(request.scope, request.receive, send) as (read_stream, write_stream),
            server.lifespan(server) as lifespan_state,
        ):

            async def serve() -> None:
                # The stream lives as long as the client stays connected: serve it in a
                # task of its own without this GET's request state, so its tool calls do
                # not hold audit events (or a scope) on a request that ends only then.
                forget_request_state()
                await serve_initialized_connection(
                    server,
                    read_stream,
                    write_stream,
                    lifespan_state=lifespan_state,
                    session_id=None,
                    protocol_version=None,
                )

            try:
                async with anyio.create_task_group() as tasks:

                    async def close() -> None:
                        tasks.cancel_scope.cancel()

                    async def serve_then_stop_watching() -> None:
                        # The client went away (the stream ended): the key watch has nothing left to close.
                        try:
                            await serve()
                        finally:
                            tasks.cancel_scope.cancel()

                    tasks.start_soon(serve_then_stop_watching)
                    tasks.start_soon(close_when_key_unusable, _stream_key_check(touch=False), close)
            finally:
                await write_stream.aclose()
        return Response()

    # Convert Starlette-style endpoint (request -> Response) to ASGI callable
    # before wrapping with ASGI middleware.
    handle_sse_asgi = request_response(handle_sse)

    # Require auth on both the SSE GET and the POST messages endpoint.
    authed_sse = _StripWWWAuthenticate(RequireAuthMiddleware(handle_sse_asgi, required_scopes=[]))
    authed_messages = _StripWWWAuthenticate(
        RequireAuthMiddleware(sse_transport.handle_post_message, required_scopes=[])
    )

    sse_app = Starlette(
        routes=[
            Route("/", endpoint=authed_sse, methods=["GET"]),
            Mount("/messages/", app=authed_messages),
        ],
        middleware=[
            Middleware(
                AuthenticationMiddleware,
                backend=BearerAuthBackend(token_verifier),
            ),
            Middleware(AuthContextMiddleware),
        ],
    )

    # ------------------------------------------------------------------
    # Mount into FastAPI  (more specific paths first)
    # ------------------------------------------------------------------

    # Every request body is capped before the SDK (or the auth check) reads it (``specivo.mcp.body_limit``).
    app.mount(f"{prefix}/sse", BodyLimit(sse_app))
    app.mount(prefix, BodyLimit(streamable_app))

    logger.info(
        "MCP mounted: Streamable HTTP at %s/, SSE at %s/sse",
        prefix,
        prefix,
    )
