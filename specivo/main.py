"""Specivo — Your work. Your knowledge. Your infrastructure.

FastAPI application entry point.
"""

import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from specivo.api.v1.meeting_media import upload_path as media_upload_path
from specivo.api.v1.router import api_router
from specivo.core.ai_usage_partitions import ready as ai_usage_partitions_ready
from specivo.core.api_audit import ApiRequestAuditMiddleware, flush_open_windows
from specivo.core.app_url import base_path
from specivo.core.audit_batch import AuditBatchMiddleware
from specivo.core.audit_batch import drain as drain_audit_batches
from specivo.core.close_on_refusal import CloseOnRefusalMiddleware
from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.core.csp import ExternalImagesPolicyMiddleware
from specivo.core.database import DB_SESSION, get_engine, replica_lifespan, replica_status
from specivo.core.error_text import describe_error
from specivo.core.exceptions import (
    AppError,
    app_error_handler,
    database_error_handler,
    http_exception_handler,
    request_validation_error_handler,
    unhandled_exception_handler,
)
from specivo.core.logging import setup_logging
from specivo.core.middleware import (
    AnonymousResponseHeadersMiddleware,
    ApiKeyScopeMiddleware,
    CSRFMiddleware,
    LocaleMiddleware,
    MarkdownRenderBudgetMiddleware,
    RateLimitHeaderMiddleware,
    RequestIDMiddleware,
    SQLDebugMiddleware,
    TokenRefreshMiddleware,
)
from specivo.core.path_guard import ControlCharacterPathMiddleware
from specivo.core.plugin_manager import PluginManager, bootstrap
from specivo.core.redis import close_redis, get_redis
from specivo.core.statement_timeout import RequestClass, StatementTimeoutMiddleware, set_local_sql, timeout_ms
from specivo.core.valkey_memory import recent_valkey_memory
from specivo.hooks.router import hooks_router
from specivo.schemas.common import HealthResponse
from specivo.scim.router import scim_error_handler, scim_router
from specivo.services.conversation_partitions import DEGRADED as PARTITIONS_DEGRADED
from specivo.services.conversation_partitions import recent_status as recent_partition_status
from specivo.services.query_embedding_relay import close_relay
from specivo.services.scim.errors import ScimError
from specivo.web.assets import load_asset_manifests, warn_if_bundles_missing
from specivo.web.router import web_router


async def _drain_audit_rows() -> None:
    """Wait (a short grace) for the audit rows of cancelled requests and finished MCP tool calls, and local counts."""
    from specivo.mcp.audit_hold import drain as drain_held_tool_audit
    from specivo.services.audit_throttle_local import flush_at_shutdown as flush_local_throttle_counts

    await drain_audit_batches()
    await drain_held_tool_audit()
    # Counts of left-out events kept in this process while Valkey was down: to Valkey, or logged as lost.
    await flush_local_throttle_counts()


async def _close_shared_clients() -> None:
    """Close the process-wide clients, last thing on shutdown."""
    from specivo.realtime.publisher import drain as drain_live_events

    await close_relay()
    # Control messages still waiting for a retry, after every write above and while Redis is open (bounded).
    await drain_live_events()
    await close_redis()
    await get_engine().dispose()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(debug=settings.debug)

    # Frontend bundles are generated, not committed. Start anyway, but say so
    # loudly: without them pages render with no Specivo CSS/JS.
    warn_if_bundles_missing()

    # What conversations ask core (ports), the meeting policy and the passage link hooks.
    from specivo.services import conversation_ports

    conversation_ports.install()

    # Security-relevant SSO settings (insecure http identity providers).
    from specivo.services.sso.log import log_startup_warnings

    log_startup_warnings(settings)

    # Webhook, SSO, SCIM and email URLs are built from APP_URL: say so when a
    # production instance still points it at this machine.
    from specivo.core.app_url import log_app_url_warning

    log_app_url_warning(settings, component="web app")

    # Eagerly validate DB and Redis connectivity at startup so the container
    # fails fast rather than surfacing errors on the first request.
    engine = get_engine()
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))

    redis = await get_redis()
    await redis.ping()

    # Warn (do not fail) if Redis is running without AOF persistence.
    # In that configuration, MCP session metadata does not survive a
    # Redis restart, so attribution and telemetry will have gaps.
    from specivo.mcp.session_store import check_redis_persistence

    if not await check_redis_persistence(redis):
        logging.getLogger(__name__).warning(
            "Redis AOF persistence is disabled (appendonly=no). "
            "MCP session metadata will not survive a Redis restart. "
            "Enable AOF with 'valkey-server --appendonly yes' to keep "
            "attribution and telemetry intact across restarts."
        )

    # Load brand_name from DB settings for template rendering
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.web.deps import set_brand_name

    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        from sqlalchemy import select as _select

        from specivo.models.setting import Setting

        result = await session.execute(_select(Setting).where(Setting.key == "brand_name"))
        row = result.scalar_one_or_none()
        if row and row.value:
            set_brand_name(row.value)

        # Seed the workspace default-language override from DB settings so the
        # LocaleMiddleware resolver honours the admin choice from the first request.
        from specivo.core.locales import get_available_locales
        from specivo.core.runtime_settings import set_default_language_override
        from specivo.services.settings_service import SettingsService

        all_settings = await SettingsService().get_all(session)
        default_lang = all_settings.get("default_language")
        if default_lang and default_lang in get_available_locales():
            set_default_language_override(default_lang)

    # Agent sessions read model built by older code (or never): queue its backfill once.
    from specivo.services.agent_work_session_backfill import enqueue_backfill_if_behind

    async with AsyncSession(bind=engine, expire_on_commit=False) as session:
        await enqueue_backfill_if_behind(session)

    # Start the MCP session manager (Streamable HTTP transport needs an
    # active task group).  Must be entered before ``yield`` so it is live
    # when requests arrive, and torn down after ``yield`` on shutdown.
    from specivo.mcp.mount import get_mcp_session_manager

    mcp_sm = get_mcp_session_manager()
    # Live updates: the hub, its Redis subscriber and the session re-check.
    # On shutdown every socket is closed with 1001 (the client reconnects).
    realtime = None
    if settings.realtime_enabled:
        from specivo.realtime.router import create_runtime

        realtime = create_runtime()
        await realtime.start()
    app.state.realtime = realtime
    try:
        async with replica_lifespan():
            if mcp_sm is not None:
                async with mcp_sm.run():
                    yield
            else:
                yield
    finally:
        app.state.realtime = None
        if realtime is not None:
            await realtime.stop()
        # Let cancelled requests and MCP tool calls finish writing their audit rows (a short grace), then write
        # the read windows that are still open, so a restart loses no row.
        await _drain_audit_rows()
        await flush_open_windows()

    await _close_shared_clients()


_plugin_manager: PluginManager | None = None


def get_plugin_manager() -> PluginManager:
    """Return the application-wide PluginManager singleton.

    Raises ``RuntimeError`` if ``create_app()`` has not been called yet.
    """
    if _plugin_manager is None:
        raise RuntimeError("PluginManager is not initialized — create_app() has not been called")
    return _plugin_manager


async def _system_partition_status(session: AsyncSession) -> str:
    status = await recent_partition_status(session)
    if status not in PARTITIONS_DEGRADED and not await ai_usage_partitions_ready(session):
        return "missing"
    return status


def create_app() -> FastAPI:  # noqa: C901, PLR0915
    global _plugin_manager

    settings = get_settings()
    sp = base_path(settings)

    # Disable built-in docs/openapi endpoints — we mount admin-only versions below.
    application = FastAPI(
        title=settings.app_name,
        description=(
            "Your work. Your knowledge. Your infrastructure."
            " Self-hosted platform for project tracking, knowledge base,"
            " and AI-safe automation."
        ),
        version=settings.version,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Store the intended paths so the admin-only routes can reference them.
    _openapi_url = f"{sp}{settings.api_v1_prefix}/openapi.json"
    _docs_url = f"{sp}/docs"
    _redoc_url = f"{sp}/redoc"

    # REST request audit — innermost, so it sees the status the application answered
    # with; writes its rows after the response (specivo.core.api_audit).
    application.add_middleware(ApiRequestAuditMiddleware)

    # CSRF — double-submit cookie pattern for state-changing requests.
    # The recording upload's body is never read for a csrf_token field: its token comes in the header.
    media_upload = media_upload_path(f"{sp}{api_router.prefix}")
    application.add_middleware(CSRFMiddleware, header_only=media_upload)

    # Audit batch — collects audit events during the request and flushes
    # them in a single batch INSERT after the response is sent.
    application.add_middleware(AuditBatchMiddleware)

    # SQL debug — per-request query profiler (headers + log).  Only active
    # when debug=True so production adds zero overhead.
    if settings.debug:
        application.add_middleware(SQLDebugMiddleware)

    # Rate limit headers — copies X-RateLimit-* headers from request.state
    # onto the response at the ASGI level so they survive endpoints that
    # return their own Response objects (e.g. JSONResponse).
    application.add_middleware(RateLimitHeaderMiddleware)

    # Anonymous responses — Cache-Control: no-store and a Vary naming the
    # headers that decide who the caller is, so nothing shared caches a page
    # served to a visitor without an account.
    application.add_middleware(AnonymousResponseHeadersMiddleware)

    # Silent token refresh — sets auth cookies on the response when
    # get_current_user_optional() transparently rotated an expired access
    # token using the refresh_token cookie.
    application.add_middleware(TokenRefreshMiddleware)

    # Locale — detect language from cookie/header and activate per-request.
    application.add_middleware(LocaleMiddleware)

    # Markdown render budget — CPU time shared by every Markdown field
    # rendered for one request.
    application.add_middleware(MarkdownRenderBudgetMiddleware)

    # External images — one snapshot of the policy per request: Markdown rendering
    # follows it and the CSP img-src lists the same sites (specivo.core.csp).
    application.add_middleware(ExternalImagesPolicyMiddleware)

    # API key project limit — reset around every request so the limit set by
    # authentication never outlives it.
    application.add_middleware(ApiKeyScopeMiddleware)

    # Trusted hosts — reject requests with unexpected Host headers in production
    if settings.allowed_hosts != ["*"]:
        from starlette.middleware.trustedhost import TrustedHostMiddleware

        application.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

    # CORS — must be added before routers so the middleware wraps all routes.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Statement timeout — the request class (read, write, report, health) of each
    # request, which decides the statement_timeout its transactions get
    # (specivo.core.statement_timeout). Outside everything below so that sessions
    # opened after the response (audit rows) and streamed bodies keep it.
    application.add_middleware(StatementTimeoutMiddleware)

    # Connection: close on every refusal of a meeting recording upload, so the rest of a
    # body that will not be taken is not read. Outside everything but the request ID, so
    # refusals made by the middleware inside it (CSRF, TrustedHost) close too.
    application.add_middleware(CloseOnRefusalMiddleware, method="POST", path=media_upload)

    # Paths with control characters (a decoded %0A, say) are refused (400) before any
    # middleware or route matches the path, so every matcher above sees the same paths
    # the router does (specivo.core.path_guard).
    application.add_middleware(ControlCharacterPathMiddleware)

    # Request ID and security headers — added LAST so it is the outermost
    # middleware: add_middleware inserts at the front of the stack, so the
    # last one added runs first. Responses made by the middleware inside it
    # (CSRF 403, TrustedHost 400, CORS preflight) then carry the security
    # headers too. Starlette's ServerErrorMiddleware (unhandled 500s) always
    # wraps the whole stack and cannot be reached from here.
    application.add_middleware(RequestIDMiddleware)

    # Plugin system — load plugins and build the process-wide registries
    # (services, features, password hashers). Shared with the import CLI and
    # the Celery worker through ``bootstrap`` so every process sees the same
    # plugins.
    pm = bootstrap(settings)

    # Initialize the metadata target registry with core targets so
    # plugins can extend it in their on_startup hooks.
    from specivo.core.metadata_targets import get_metadata_target_registry

    get_metadata_target_registry()

    # Register notification channels
    from specivo.services.channels.registry import register_core_channels

    register_core_channels()

    # Register the core inbound mail handlers (plugin handlers come with ``bootstrap``)
    from specivo.services.inbound_mail.registry import register_core_handlers

    register_core_handlers()

    _plugin_manager = pm

    # Register plugin locale directories for i18n catalog merging.
    from specivo.core.i18n import _extra_locale_dirs

    for plugin in pm.plugins:
        for locale_dir, domain in plugin.get_locale_dirs():
            _extra_locale_dirs.append((locale_dir, domain))

    # Mount plugin static directories (plugin CSS/JS), under the prefix like
    # every other page asset.
    for plugin in pm.plugins:
        for dir_path, url_path in plugin.get_static_dirs():
            if dir_path.exists():
                application.mount(
                    f"{sp}{url_path}",
                    StaticFiles(directory=str(dir_path)),
                    name=f"static_{plugin.name}",
                )

    # Content-hashed bundle filenames (from the esbuild manifests) for cache
    # busting in templates.
    from specivo.web.deps import setup_plugin_assets, setup_versioned_assets

    setup_versioned_assets(load_asset_manifests())

    # Collect plugin CSS/JS asset URLs for auto-inclusion in base.html.
    setup_plugin_assets(pm.plugins)

    # Run plugin on_startup hooks (e.g. a plugin adding its own middleware)
    for plugin in pm.plugins:
        plugin.on_startup(application)

    # Error handlers — register most specific first. Starlette types every
    # handler as taking a plain Exception, so the narrower ones need an ignore.
    application.add_exception_handler(RequestValidationError, request_validation_error_handler)  # type: ignore[arg-type]
    application.add_exception_handler(AppError, app_error_handler)  # type: ignore[arg-type]
    # A statement cut off by the statement timeout; other database errors are re-raised.
    application.add_exception_handler(DBAPIError, database_error_handler)
    application.add_exception_handler(ScimError, scim_error_handler)
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    application.add_exception_handler(Exception, unhandled_exception_handler)

    # robots.txt and the sitemap — always at the root, not behind the stealth
    # prefix. See specivo.web.search_engines.
    from specivo.web.search_engines import router as search_engines_router

    application.include_router(search_engines_router)

    # PWA manifest — dynamic so it reflects the current brand_name setting.
    # Under the prefix, and so are its start URL, scope and icon: the
    # installed app opens, and stays, inside the prefix.
    @application.get(f"{sp}/manifest.json", include_in_schema=False)
    async def pwa_manifest():
        from specivo.web.deps import get_brand_name

        name = get_brand_name()
        return {
            "name": name,
            "short_name": name,
            "description": f"{name} — project tracking and knowledge base",
            "start_url": f"{sp}/",
            "scope": f"{sp}/",
            "display": "standalone",
            "background_color": "#12102e",
            "theme_color": "#12102e",
            "icons": [
                {
                    "src": f"{sp}/static/img/favicon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any maskable",
                }
            ],
        }

    # API router — behind stealth prefix when configured
    application.include_router(api_router, prefix=sp)

    # Plugin routers — mounted after core API router so plugin endpoints
    # are available under the same /api/v1 prefix.
    api_v1_prefix = f"{sp}{settings.api_v1_prefix}"
    for plugin in pm.plugins:
        for router_entry in plugin.get_routers(prefix=api_v1_prefix):
            plugin_router, kwargs = router_entry
            application.include_router(plugin_router, **kwargs)

    # Live updates: the WebSocket at {prefix}/ws/ (the ticket endpoint is in
    # the API router). The lifespan starts the hub it serves.
    from specivo.realtime.router import router as realtime_ws_router

    application.include_router(realtime_ws_router, prefix=sp)

    # Incoming webhooks — behind stealth prefix
    application.include_router(hooks_router, prefix=sp)

    # SCIM provisioning (identity providers) — behind stealth prefix
    application.include_router(scim_router, prefix=sp)

    # Static files — behind the stealth prefix, like the pages that load them.
    application.mount(f"{sp}/static", StaticFiles(directory="specivo/static"), name="static")

    # Serve user avatar photos from the external data mount (prefixed too).
    _avatar_dir = Path(settings.avatar_upload_dir)
    _avatar_dir.mkdir(parents=True, exist_ok=True)
    # Meeting recordings' directory exists before the isolated media worker mounts it (else Docker
    # would create it as root, and the app could not write to it).
    with suppress(OSError):
        (Path(settings.attachment_upload_dir) / MEETING_MEDIA_SUBDIR).mkdir(parents=True, exist_ok=True)
    application.mount(f"{sp}/data/avatars", StaticFiles(directory=str(_avatar_dir)), name="avatars")

    # MCP server — Streamable HTTP + SSE transports, behind stealth prefix.
    # Must be mounted BEFORE the web router (catch-all paths).
    from specivo.mcp.mount import mount_mcp

    mount_mcp(application, prefix=f"{sp}/mcp")

    # Web pages — behind stealth prefix, AFTER API router (catch-all paths)
    application.include_router(web_router, prefix=sp)

    # Health check — behind stealth prefix.
    # Returns minimal info publicly; detailed diagnostics require admin auth.
    @application.get(f"{sp}/health/", response_model=HealthResponse, response_model_exclude_none=True, tags=["system"])
    async def health_check():
        """Check database and Redis connectivity, and Valkey's memory.

        The status of each part (``ok``/``error``) and of Valkey's memory
        (``redis_memory``: ``ok``, ``high`` past ``VALKEY_MEMORY_WARN_MB``, or
        ``unknown``), never the version or numbers. The bundled nginx serves
        this route only to internal networks.
        ``partitions``: ``missing`` when a conversation kind in use or AI usage
        lacks a required monthly partition (a worker creates it),
        ``blocked`` when a month is pointed into by history rows of another
        month (kept in the default partition, never dropped: see the admin
        dashboard; read by the daily partition task and kept in Valkey, so
        this request does not scan), ``ok``, or ``unknown`` when the database
        could not be asked or there is no recent reading of the blocked months
        (deliberately not ``degraded``: a fresh install has no reading yet).
        Overall ``degraded`` when a part fails, the memory is high or a
        partition is missing or blocked; the answer is 200 either way, so the container
        health check does not restart anything for it.
        """
        db_status = "ok"
        redis_status = "ok"
        memory_status = "unknown"

        partitions_status = "unknown"

        try:
            engine = get_engine()
            async with engine.connect() as conn:
                # A plain connection, not a request session: its short limit is set here (0: the server's own).
                if health_ms := timeout_ms(RequestClass.HEALTH):
                    await conn.execute(text(set_local_sql(health_ms)))
                await conn.execute(text("SELECT 1"))
                with suppress(Exception):  # a failed read leaves it unknown; the database itself answered
                    async with AsyncSession(bind=conn) as session:
                        partitions_status = await _system_partition_status(session)
        except Exception as exc:  # noqa: BLE001 - the health check reports any failure as "error"
            logging.getLogger(__name__).error("Health check DB error: %s", describe_error(exc))
            db_status = "error"

        try:
            r = await get_redis()
            await r.ping()
        except Exception as exc:  # noqa: BLE001 - the health check reports any failure as "error"
            logging.getLogger(__name__).error("Health check Redis error: %s", describe_error(exc))
            redis_status = "error"
        else:
            with suppress(Exception):  # a server that refuses INFO is still up: memory unknown
                memory_status = (await recent_valkey_memory(r, settings.valkey_memory_warn_mb)).status

        replica = replica_status()
        healthy = (
            db_status == "ok"
            and redis_status == "ok"
            and memory_status != "high"
            and partitions_status not in PARTITIONS_DEGRADED
            and replica in (None, "ok")
        )
        overall = "ok" if healthy else "degraded"

        # Statuses only: no version, no numbers.
        return HealthResponse(
            status=overall,
            database=db_status,
            redis=redis_status,
            redis_memory=memory_status,
            partitions=partitions_status,
            replica=replica,
            version="",
        )

    # ------------------------------------------------------------------
    # Admin-only OpenAPI / docs endpoints
    # ------------------------------------------------------------------
    # Returns 404 (not 401/403) for non-admin or unauthenticated requests
    # to avoid revealing that these endpoints exist.

    async def _require_admin(request: Request, db_dep) -> bool:
        """Return True if the request is from an admin user, False otherwise.

        In debug mode, docs are open to everyone (no auth required).
        """
        if settings.debug:
            return True

        from specivo.core.security import get_current_user as _get_user

        try:
            user = await _get_user(request, db_dep)
        except AppError:  # not signed in or refused: the docs answer 404; any other error fails the request
            return False
        from specivo.services.api_key_scope import is_global_admin

        return is_global_admin(user)

    @application.get(_openapi_url, include_in_schema=False)
    async def openapi_schema(request: Request, db: AsyncSession = DB_SESSION):
        if not await _require_admin(request, db):
            raise HTTPException(status_code=404)
        return application.openapi()

    @application.get(_docs_url, include_in_schema=False, response_class=HTMLResponse)
    async def swagger_ui(request: Request, db: AsyncSession = DB_SESSION):
        if not await _require_admin(request, db):
            raise HTTPException(status_code=404)
        return get_swagger_ui_html(
            openapi_url=_openapi_url,
            title=f"{settings.app_name} — Swagger UI",
        )

    @application.get(_redoc_url, include_in_schema=False, response_class=HTMLResponse)
    async def redoc_ui(request: Request, db: AsyncSession = DB_SESSION):
        if not await _require_admin(request, db):
            raise HTTPException(status_code=404)
        return get_redoc_html(
            openapi_url=_openapi_url,
            title=f"{settings.app_name} — ReDoc",
        )

    return application


app = create_app()
