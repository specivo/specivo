"""Application configuration via pydantic-settings."""

import logging
import re
from datetime import UTC, datetime
from functools import lru_cache
from importlib.metadata import version as _pkg_version
from typing import Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from specivo.core.constants import MEETING_MEDIA_MAX_SIZE_MB_CEILING
from specivo.core.postgres_support import GUIDE_DATABASE_TLS_URL


def _default_available_languages() -> list[str]:
    """Default factory for ``available_languages``.

    Returns the language codes with a compiled core catalog (en, es, fr,
    ru, zh). Imported lazily inside the function to avoid an import cycle
    between ``core.config`` and ``core.locales``.
    """
    from specivo.core.locales import get_available_locales

    return get_available_locales()


# A plain ASCII host name: dot-separated labels of letters, digits and inner
# hyphens. Used for the domain part of Message-IDs and List-Id.
_MAIL_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)


def is_mail_domain(value: str) -> bool:
    """Whether *value* (lowercase) is a host name usable in a Message-ID."""
    return bool(_MAIL_DOMAIN_RE.match(value))


#: The shortest ``AGENT_ACTIVITY_RETENTION_DAYS`` other than 0 (keep everything).
_MIN_AGENT_ACTIVITY_RETENTION_DAYS = 30


_ALLOWED_FTS_LANGUAGES: frozenset[str] = frozenset(
    {
        "simple",
        "arabic",
        "armenian",
        "basque",
        "catalan",
        "danish",
        "dutch",
        "english",
        "finnish",
        "french",
        "german",
        "greek",
        "hindi",
        "hungarian",
        "indonesian",
        "irish",
        "italian",
        "lithuanian",
        "nepali",
        "norwegian",
        "portuguese",
        "romanian",
        "russian",
        "serbian",
        "spanish",
        "swedish",
        "tamil",
        "turkish",
        "yiddish",
    }
)


# Upper bound for ``sso_clock_skew_seconds``: more leeway than this would let
# tokens outlive their expiry by a meaningful margin.
SSO_MAX_CLOCK_SKEW_SECONDS = 300


# Keys that ship in the repository, the compose files, the examples or the
# test suites. Anyone can read them, so a stack that signs tokens with one of
# them is open to forged sign-ins. Matched on the lower-cased value.
_PUBLIC_SECRET_KEY_PREFIXES = (
    "dev-insecure",
    "dev-secret-key",
    "change-me",
    "changeme",
    "ci-test-secret",
    "a-long-random-string",
    "any-string-of-at-least",
)
# The only public keys ``allow_insecure_secret_key`` lets through: the ones the
# dev overlay and the test suites use. Any other placeholder stays refused.
DEV_SECRET_KEYS = frozenset(
    {
        "dev-secret-key-minimum-32-bytes-for-hs256-signing",
        "ci-test-secret-key-minimum-32-bytes-for-hs256",
    }
)


def is_public_secret_key(value: str) -> bool:
    """True for a SECRET_KEY that is a placeholder or published in the source."""
    return value.strip().lower().startswith(_PUBLIC_SECRET_KEY_PREFIXES)


# Passwords of the bundled PostgreSQL and Valkey. A value this short, or one of these
# published ones, is refused when DATABASE_URL or REDIS_URL names the bundled
# service (host ``db`` or ``valkey``). scripts/configure.py keeps its own copy of
# the list (it runs without the package); a test keeps the two equal.
MIN_SERVICE_PASSWORD_CHARS = 16
PUBLISHED_SERVICE_PASSWORDS = frozenset(
    {
        "specivo",
        "dev",
        "dev-valkey-password",
        "password",
        "passw0rd",
        "changeme",
        "change-me",
        "postgres",
        "valkey",
        "redis",
        "secret",
        "test",
        "admin",
        "123456",
    }
)
# The only weak passwords ``allow_insecure_secret_key`` lets through: the ones the dev
# overlay uses for its db and valkey services.
DEV_SERVICE_PASSWORDS = frozenset({"specivo", "dev-valkey-password"})
_BUNDLED_SERVICE_HOSTS = {"db": "DATABASE_URL", "valkey": "REDIS_URL"}


def _hosts_of(value: object) -> list[str]:
    """Every host in a driver's ``host`` option: a string, or a list or tuple of them.

    A string may hold several hosts separated by commas, each with a port (``db:5432``)
    or in brackets (``[::1]:5432``). Hosts come back lower-cased, without port or brackets.
    """
    if value is None:
        return []
    items = list(value) if isinstance(value, list | tuple | set | frozenset) else [value]
    hosts: list[str] = []
    for item in items:
        for part in str(item).split(","):
            host = part.strip().lower()
            if host.startswith("["):
                host = host[1 : host.find("]")] if "]" in host else host[1:]
            elif host.count(":") == 1:
                host = host.split(":", 1)[0]
            if host:
                hosts.append(host)
    return hosts


def _hosts_and_passwords(setting: str, url: str) -> tuple[list[str], list[str]]:
    """The hosts and decoded passwords a client would really connect with for ``url``.

    The client libraries' own parsers are used, not ``urlsplit``: SQLAlchemy and redis-py
    accept characters in a password that end the address for ``urlsplit``, query
    arguments (``?host=...``, ``?password=...``) override the authority part, and a driver
    may take several hosts. For the database that is the driver's ``create_connect_args``.
    A URL that cannot be parsed but names a bundled service (``@db`` or ``@valkey``) is
    returned as that service with no password, so it is refused rather than skipped.
    """
    try:
        if setting == "DATABASE_URL":
            from sqlalchemy.engine import make_url

            parsed = make_url(url)
            _, options = parsed.get_dialect()().create_connect_args(parsed)
        else:
            from redis.connection import parse_url

            options = parse_url(url)
        password = options.get("password")
        passwords = [str(p) for p in password] if isinstance(password, list | tuple) else [str(password or "")]
        return _hosts_of(options.get("host")), passwords
    except Exception:  # noqa: BLE001 - any parse failure is handled the same way
        import re

        named = re.search(r"(?:@|host=|,)\s*(db|valkey)(?=[:,/?&#\s]|$)", url, re.IGNORECASE)
        return ([named.group(1).lower()], [""]) if named else ([], [""])


# libpq's TLS file options. asyncpg does not take them as connection arguments (a URL
# that holds one fails with "unexpected keyword argument"); it reads the files from
# these environment variables instead.
_LIBPQ_SSL_FILE_OPTIONS = {
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "sslcrl": "PGSSLCRL",
}


# Other libpq connection options asyncpg has no argument for: a URL with one would fail
# at connect time with "unexpected keyword argument".
_LIBPQ_ONLY_OPTIONS = (
    "sslpassword",
    "sslnegotiation",
    "sslcompression",
    "sslcertmode",
    "sslsni",
    "requiressl",
    "channel_binding",
    "gssencmode",
)


class DatabaseUrlError(ValueError):
    """A DATABASE_URL Specivo refuses. The message never holds the URL (it has the password)."""


def normalize_database_url(url: str, *, setting: str = "DATABASE_URL") -> str:
    """``url`` as Specivo connects with it: through asyncpg, with libpq's TLS mode spelled the asyncpg way.

    - Any PostgreSQL URL (``postgresql://``, ``postgres://``, ``postgresql+psycopg://``)
      gets the asyncpg driver, since Specivo runs only on asyncpg. Managed services
      hand out ``postgresql://`` URLs.
    - libpq's ``sslmode=`` becomes asyncpg's ``ssl=`` (the same mode names:
      ``disable`` ... ``verify-full``).
    - libpq's TLS file options (``sslrootcert`` and the like) are refused with the
      environment variable to set instead, rather than failing later at connect time.

    Anything else (another backend, a URL that does not parse) comes back unchanged, so
    the error the driver gives stays the one the user sees.
    """
    from sqlalchemy.engine import make_url

    try:
        parsed = make_url(url)
    except Exception:  # noqa: BLE001 - an unparsable URL is reported where it is used
        return url
    backend = parsed.drivername.split("+", 1)[0]
    if backend not in ("postgresql", "postgres"):
        return url
    changed = parsed.drivername != "postgresql+asyncpg"
    query = dict(parsed.query)
    for option, variable in _LIBPQ_SSL_FILE_OPTIONS.items():
        if option in query:
            raise DatabaseUrlError(
                f"{setting} holds {option}=, which the database driver does not read from the URL. "
                f"Remove it and set {variable} to the file's path in the containers' environment (.env) "
                f"instead. See {GUIDE_DATABASE_TLS_URL}"
            )
    unsupported = [option for option in _LIBPQ_ONLY_OPTIONS if option in query]
    if unsupported:
        raise DatabaseUrlError(
            f"{setting} holds {', '.join(unsupported)}, which the database driver (asyncpg) does not support. "
            f"Remove it; for TLS, sslmode= (or ssl=) and the PGSSL* variables are what it reads. "
            f"See {GUIDE_DATABASE_TLS_URL}"
        )
    if "sslmode" in query:
        mode = query.pop("sslmode")
        if isinstance(mode, tuple) or ("ssl" in query and query["ssl"] != mode):
            raise DatabaseUrlError(f"{setting} sets the TLS mode more than once (sslmode= and ssl=). Keep one.")
        query["ssl"] = mode
        changed = True
    if not changed:
        return url
    return parsed.set(drivername="postgresql+asyncpg", query=query).render_as_string(hide_password=False)


def is_weak_service_password(value: str) -> bool:
    """True for a password that is empty, shorter than 16 characters or a published value."""
    return len(value) < MIN_SERVICE_PASSWORD_CHARS or value.lower() in PUBLISHED_SERVICE_PASSWORDS


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # A rejected value (SECRET_KEY above all) must not be echoed back in the
        # error text, which ends up in logs.
        hide_input_in_errors=True,
    )

    # Database — no defaults, MUST be set via .env or the environment
    database_url: str = Field(repr=False)
    database_replica_url: str = Field(default="", repr=False)

    # Redis — no default, MUST be set via .env or the environment
    redis_url: str = Field(repr=False)
    # Celery broker — defaults to redis_url. Override to isolate Celery from cache.
    celery_broker_url: str = Field(default="", repr=False)
    # MiB of Valkey memory past which the health endpoint reports redis_memory
    # "high" and the check-valkey-memory task logs a warning (specivo.core.valkey_memory).
    # 0: only a maxmemory set on the server warns (at 80% of it).
    valkey_memory_warn_mb: int = Field(default=512, ge=0)

    # Auth — no default for secret_key, MUST be set. It signs tokens and derives
    # the key that encrypts stored secrets. Known public keys are refused unless
    # ``allow_insecure_secret_key`` is set, which only the dev overlay and the
    # test suites do.
    secret_key: str = Field(repr=False)
    allow_insecure_secret_key: bool = False
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30
    bcrypt_rounds: int = 12
    password_reset_token_expire_hours: int = 24
    app_url: str = "http://localhost:8030"  # Public base URL for links in emails

    # Registration
    registration_mode: str = "open"  # open, invite_only, disabled
    captcha_enabled: bool = False

    # Password policy
    password_min_length: int = 8  # minimum 6, enforced by validator

    # Legacy password hashes — accounts imported from another system keep their
    # password until their first sign-in, which replaces the hash with a native
    # bcrypt one. See ``specivo.services.password_hashers``.
    # Dotted paths to extra hasher classes, for a hasher shipped as one module
    # rather than as a plugin (``INSTALLED_PLUGINS``).
    password_hashers: list[str] = []
    # Allowlist of legacy algorithm ids that may verify a sign-in, and that the
    # importer may store. Empty: no legacy hash ever verifies.
    legacy_password_algorithms: list[str] = []
    # After this moment no legacy hash verifies, and the owners of the accounts
    # still holding one have to use password recovery. A naive value is UTC.
    legacy_password_hashes_expire_at: datetime | None = None

    # App
    debug: bool = False
    app_name: str = "Specivo"
    version: str = _pkg_version("specivo")
    api_v1_prefix: str = "/api/v1"

    # Stealth mode — secret URL prefix for all routes.
    # When set, the whole instance (web pages, static assets, API, MCP, docs,
    # health, hooks, SCIM) is served under this prefix, making it invisible to
    # scanners probing known URLs. Only robots.txt and the sitemap stay at the
    # root. Normalized to "/seg[/seg...]"; read it through
    # specivo.core.app_url.base_path().
    # Example: STEALTH_PREFIX=/s3cr3t → /s3cr3t/api/v1/projects
    stealth_prefix: str = ""

    # CORS — comma-separated origins allowed to call the API from a browser
    # with credentials. Empty by default: the UI is served from the same
    # origin and needs none, and every listed origin can act with a signed-in
    # user's cookies.
    cors_origins: list[str] = []
    cors_allow_credentials: bool = True

    # Trusted hosts — comma-separated, used by TrustedHostMiddleware in production
    allowed_hosts: list[str] = ["*"]

    # robots.txt — default content. Overridable from admin settings (key: "robots_txt").
    # When this is not set explicitly and search engine indexing applies, a
    # robots.txt allowing the anonymously readable pages is generated instead
    # (``specivo.services.search_engine_service``).
    robots_txt: str = "User-agent: *\nDisallow: /\n"
    # Let search engines index the pages anonymous visitors can read (public
    # projects opted in to anonymous access while that switch is on). Off by
    # default; the admin setting "search_engine_indexing" overrides it.
    search_engine_indexing: bool = False

    # SMTP — email notification delivery
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = Field(default="", repr=False)
    smtp_from: str = "noreply@specivo.dev"
    smtp_tls: bool = True
    # Domain in the Message-ID and List-Id of outgoing mail. Empty: the
    # domain of SMTP_FROM.
    smtp_message_id_domain: str = ""

    # Incoming mail (``specivo.services.inbound_mail``): where raw messages are
    # stored (on the data volume, like ATTACHMENT_UPLOAD_DIR; one file per
    # message, mode 0600), the largest message accepted (a larger one is
    # logged as ``rejected / too_large`` from its headers only), how long a raw
    # message is kept, and how long its log row is kept (the row is the dedupe
    # record, so it outlives the raw file; at least as long as the raw file).
    # The instance switch ``mail_in.enabled`` (Administration) turns it on.
    mail_in_storage_dir: str = "data/mail_in"
    mail_in_max_message_mb: int = Field(default=25, ge=1, le=100)
    mail_in_reply_user_per_hour: int = Field(default=30, ge=1)
    mail_in_reply_issue_per_hour: int = Field(default=60, ge=1)
    mail_in_notice_per_hour: int = Field(default=3, ge=1)
    mail_in_notice_per_day: int = Field(default=10, ge=1)
    mail_in_raw_retention_days: int = Field(default=30, ge=1, le=365)
    mail_in_log_retention_days: int = Field(default=400, ge=30, le=3650)
    # Mail sources (``specivo.services.inbound_mail.sources``): requests per
    # minute per client address on the HTTP source, messages delivered per
    # source per hour (the HTTP source answers 429 over it, the IMAP poller
    # stops for the run), and the most raw mail kept on disk at once (a
    # delivery that would pass it is refused as temporary, so the origin keeps
    # the mail and retries; at least MAIL_IN_MAX_MESSAGE_MB).
    mail_in_http_rate_limit_per_minute: int = Field(default=120, ge=1)
    mail_in_source_messages_per_hour: int = Field(default=600, ge=1)
    mail_in_storage_quota_mb: int = Field(default=10240, ge=1)
    # The longest the HTTP source waits for a message's body, in seconds (408
    # after it): a sender that trickles its body cannot hold a worker.
    mail_in_http_read_seconds: float = Field(default=120.0, gt=0, le=3600)
    # How many deliveries one process runs at once (the quota check and the
    # store); one more waits at most a few seconds, holding no database
    # connection, and is then refused as temporary.
    mail_in_delivery_concurrency: int = Field(default=4, ge=1, le=64)
    # The IMAP poller (``sources.imap``, task ``poll_mail_sources``): how often
    # it runs (seconds), the most messages and the longest time it spends on
    # one mailbox per run (the rest waits for the next run), and the timeout
    # of each network step (connect, every read and write) in seconds.
    mail_in_poll_interval_seconds: int = Field(default=60, ge=10, le=3600)
    mail_in_poll_batch: int = Field(default=50, ge=1, le=1000)
    mail_in_poll_source_seconds: int = Field(default=60, ge=5, le=600)
    mail_in_imap_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # The longest one IMAP command may take in all (a 25 MB fetch on a slow
    # line included), in seconds: a server that answers a byte at a time, each
    # within the timeout above, cannot hold the poller.
    mail_in_imap_command_seconds: float = Field(default=300.0, gt=0, le=3600)
    # The IMAP poller connects only to public addresses (it resolves the host
    # right before connecting); an internal mail server (a local Dovecot, a
    # server on the LAN) needs this on. An operator setting, not an admin one:
    # an administrator could otherwise point the poller at internal services.
    mail_in_imap_allow_private_networks: bool = False

    # Custom themes — directory for user-provided theme overrides.
    # Relative to app root, inside the data mount. Missing dir is silently ignored.
    custom_themes_dir: str = "data/themes"

    # Custom error pages — directory for user-provided error page overrides.
    # Only predefined filenames are loaded: 403.html, 404.html, 500.html.
    # Relative to app root, inside the data mount. Missing dir is silently ignored.
    custom_errors_dir: str = "data/errors"

    # Attachments
    attachment_upload_dir: str = "data/attachments"
    attachment_max_size_mb: int = 50
    # Images from other sites that Specivo copies (the "copy" mode of the external images
    # setting, ``specivo.services.external_image_copies``): the total size of all copies.
    # A download that would pass it is not stored (status ``over_quota``). Each copy is also
    # held to ``attachment_max_size_mb``.
    external_image_copy_quota_mb: int = Field(default=1024, ge=0)
    # Downloads the beat dispatcher hands to the worker each minute (``dispatch_external_image_copies``):
    # the drain rate of waiting copies, kept small so they never crowd out mail and notifications.
    external_image_copy_batch: int = Field(default=10, ge=1, le=100)
    # Nightly sweep of attachment files no row points at (``sweep_orphan_attachments``,
    # ``specivo.services.attachment_file_sweep``): "delete" moves them to
    # ``<upload dir>/.sweep-trash/<day>/``, "dry_run" only logs each one, "off"
    # leaves them. The trash keeps a day's files ``attachment_sweep_trash_days``
    # (0: purged in the same run). The brake (moves nothing, logs an ERROR) fires
    # when the database holds no attachment rows, when no file matches a row, when
    # more than ``..._max_files`` would go, or when more than ``..._min_files``
    # would go and they are over ``..._max_share_percent`` of the files.
    attachment_file_sweep: Literal["delete", "dry_run", "off"] = "delete"
    attachment_file_sweep_max_share_percent: int = Field(default=10, ge=0, le=100)
    attachment_file_sweep_min_files: int = Field(default=25, ge=0)
    attachment_file_sweep_max_files: int = Field(default=1000, ge=0)
    attachment_sweep_trash_days: int = Field(default=14, ge=0)

    # Meeting transcripts: the largest file a preview or an import accepts
    # (413 above it). The parsers' own limit is 5 MiB (``TRANSCRIPT_MAX_BYTES``),
    # so this can only lower it.
    meeting_transcript_max_size_mb: int = Field(default=5, ge=1, le=5)

    # Meeting media: the largest audio or video file one meeting holds (413
    # ``media_too_large`` above it). Separate from ATTACHMENT_MAX_SIZE_MB; the
    # bundled nginx passes the media route through unbuffered under a fixed 2g
    # ceiling and lets the app enforce this limit (``nginx/default.conf``).
    meeting_media_max_size_mb: int = Field(default=500, ge=1, le=MEETING_MEDIA_MAX_SIZE_MB_CEILING)
    # Bounds beyond one file (``services/meeting_media_limits.py``), each 0 to turn it off:
    # the recordings of all meetings of one project together (413 ``media_quota_exceeded``),
    # media uploads one user runs at the same time (429 ``media_uploads_busy``), media uploads
    # the whole instance runs at the same time (the same 429; the bundled nginx's cap of 200
    # is a backstop above it), stream and download responses one user has open (429
    # ``media_streams_busy``), and the free space the attachments volume keeps after an
    # upload (507 ``insufficient_storage``).
    meeting_media_project_quota_gb: int = Field(default=20, ge=0)
    meeting_media_max_concurrent_uploads: int = Field(default=2, ge=0)
    meeting_media_max_concurrent_uploads_total: int = Field(default=20, ge=0)
    meeting_media_max_streams_per_user: int = Field(default=10, ge=0)
    meeting_media_min_free_gb: int = Field(default=2, ge=0)

    # Avatar photos
    avatar_upload_dir: str = "data/avatars"
    avatar_max_size_mb: int = 5
    avatar_max_dimension: int = 256

    # Timer
    timer_max_hours: float = 12.0

    # Cache
    workflow_cache_ttl: int = 3600

    # Recurring tasks — the Celery beat poller that materialises due patterns.
    # ``beat_interval_seconds`` is the scheduler cadence; ``default_lead_time_days``
    # / ``max_lead_time_days`` cap the per-pattern look-ahead the service/schema
    # may enforce; ``batch_size`` bounds how many patterns are loaded per query.
    recurring_tasks_beat_interval_seconds: int = 3600
    recurring_tasks_default_lead_time_days: int = 30
    recurring_tasks_max_lead_time_days: int = 90
    recurring_tasks_batch_size: int = 100

    # Agent sessions
    agent_session_timeout: int = 1800

    # Security audit log: whole months kept, 0 keeps everything. An environment
    # setting on purpose, not an admin setting: how long security evidence is
    # kept must not be changeable from an admin session or key.
    audit_log_retention_months: int = Field(default=12, ge=0)
    # The audit export feed (``GET /api/v1/admin/audit/export/``) serves only rows at least this many
    # seconds old: rows are written after the response and in batches, so a newer row can still commit
    # below one already served. Raise it if a receiver reports gaps; 0 turns the guard off.
    audit_export_lag_seconds: int = Field(default=30, ge=0, le=3600)

    # Credential audit trail (``credential_audit_logs``: credentials the broker issued to agents
    # for external systems, and revocations): whole months kept, like the audit log; older rows are
    # deleted daily (``purge_credential_audit_logs``). 0 keeps everything; the shortest other value,
    # 1, still keeps the current month and the whole month before it.
    credential_audit_retention_months: int = Field(default=24, ge=0)

    # Conversations: whole months kept per kind (UTC, besides the current one), 0 keeps everything.
    # Older months are deleted daily (``apply_conversation_retention``) with their history, hidden
    # text and search index. Environment settings for the same reason as the audit log's: a lower
    # value deletes for good. A project or a chat may ask for less, never for more.
    conversation_retention_chat_months: int = Field(default=24, ge=0, le=1200)
    conversation_retention_email_months: int = Field(default=36, ge=0, le=1200)
    conversation_retention_meeting_months: int = Field(default=0, ge=0, le=1200)

    # Wiki trash: days a deleted page stays restorable before the daily purge
    # deletes it for good, with its history, comments and attachments. 0 keeps
    # the trash forever.
    wiki_trash_retention_days: int = Field(default=90, ge=0)

    # Notifications: read or done ones are deleted this many days after their
    # last event, unread ones after twice that (daily, ``purge_old_notifications``).
    # 0 keeps them all.
    notification_retention_days: int = Field(default=90, ge=0)

    # Agent work activity (the reporter's per-thread summaries: counters, timeline,
    # names): rows whose UTC day is more than this many days ago are deleted daily
    # (``purge_agent_work_activities``), and the ingest refuses records that old.
    # Usage entries, costs and the agent session rows stay. 0 keeps everything; otherwise at
    # least 30, so a reporter that was offline for a few weeks can still send its backlog.
    agent_activity_retention_days: int = Field(default=400, ge=0)

    # Search impressions (``search_impressions``: the result refs, ranks and scores of each signed-in
    # search, no text; ``specivo.services.search_impressions``). Off with false. A private project
    # stores none unless its ``search_impressions`` setting opts in. Rows older than the retention are
    # deleted daily (``purge_search_impressions``); there is no "keep forever": they are personal data.
    search_impressions_enabled: bool = True
    search_impression_retention_days: int = Field(default=90, ge=1, le=730)

    # MCP Streamable HTTP sessions.
    # How long a session may go unused before it expires: the Redis entry's
    # sliding TTL, refreshed on every request. Until then a client returning
    # with its Mcp-Session-Id (after sleep, a network drop or an api restart)
    # keeps its session; after it, the client gets HTTP 404 and re-initializes.
    mcp_session_ttl_seconds: int = Field(default=7 * 24 * 60 * 60, gt=0)
    # How long an idle session's live transport is kept in memory. Only frees
    # memory: a session reaped here is rebuilt from Redis on its next request.
    mcp_session_idle_timeout_seconds: int = Field(default=60 * 60, gt=0)

    # i18n
    default_language: str = "en"
    available_languages: list[str] = Field(default_factory=_default_available_languages)

    # Plugins — dotted paths to PluginConfig subclasses
    installed_plugins: list[str] = []

    # Rate limiting — disable for E2E / load testing environments
    rate_limit_enabled: bool = True

    # Trusted proxies: addresses (CIDRs, JSON list) of the reverse proxy that
    # connects to Specivo. Only such a peer may name the client in
    # X-Forwarded-For. Empty: the socket peer is the client. The bundled
    # docker-compose.yml sets exactly the nginx container's address.
    trusted_proxies: list[str] = []
    # How many proxies in a row stand in front of Specivo, each appending one
    # X-Forwarded-For entry; the client is the entry this many places from the
    # right (see specivo.core.client_ip). 1: nginx alone; 2: e.g. Caddy or a
    # CDN in front of nginx.
    trusted_proxy_hops: int = Field(default=1, ge=1, le=10)

    # Search
    search_fts_language: str = "english"
    search_index_comments: bool = True
    search_min_comment_length: int = 20
    search_exclude_bot_comments: bool = True
    # Semantic search through the HNSW vector index: the size of pgvector's
    # candidate list per index scan (``hnsw.ef_search``; higher finds the true
    # nearest neighbours more reliably, at some speed), and how many nearest
    # chunks are fetched per wanted result before visibility filtering.
    search_hnsw_ef_search: int = Field(default=100, ge=10, le=1000)
    search_semantic_overfetch: int = Field(default=4, ge=1, le=50)
    # Minimum cosine similarity (-1 to 1) a semantic hit needs, in semantic
    # search and for semantic-only hits in hybrid search. Unset: the default
    # for the embedding model's family (0.82 for multilingual-e5); -1 keeps
    # every nearest neighbour. See specivo.services.similarity_threshold.
    search_semantic_min_similarity: float | None = Field(default=None, ge=-1.0, le=1.0)
    # Searches per minute one client address may run, in every mode, on the
    # search page and the REST search endpoint (specivo.core.search_limits).
    # Visitors without an account and signed-in callers have separate buckets;
    # a hybrid or semantic query runs the embedding model, so neither is
    # unlimited. The signed-in limit is higher because an office behind one
    # NAT address shares it.
    search_rate_limit_anonymous_per_minute: int = Field(default=10, ge=1)
    search_rate_limit_per_minute: int = Field(default=60, ge=1)
    # Seconds a query's embedding is kept in Redis, so a repeated or paged
    # query does not run the model again. 0 turns the cache off.
    search_query_embedding_cache_seconds: int = Field(default=300, ge=0)
    # Where a search query is embedded when the cache has no vector for it.
    # "worker": by the process that already holds the model for indexing (the
    # celery-embeddings service, or whichever worker consumes EMBEDDING_QUEUE),
    # asked through Valkey, so the API never loads a model. "local": in the API
    # process itself, for a setup with no Celery worker; each API process then
    # loads its own copy of the model. When the worker does not answer within
    # the timeout (down, busy or still loading), search falls back to keyword
    # matching (specivo.services.query_embedding_relay).
    search_query_embedder: Literal["worker", "local"] = "worker"
    search_query_embedding_timeout_seconds: float = Field(default=3.0, gt=0, le=10)
    # Days a replaced (retired) embedding model keeps its vectors before a daily
    # task drops them with the model, so the replacement can be rolled back
    # meanwhile (specivo.services.embedding_model_lifecycle). 0 never drops one
    # on its own; an administrator drops it.
    embedding_retired_drop_after_days: int = Field(default=7, ge=0)
    # Which text of meetings and chats is embedded for semantic search:
    # "recent" (said in the last 12 months, what a search covers unless it
    # names dates), "all", or "off". Full-text search covers all of it always.
    conversation_embeddings: Literal["recent", "all", "off"] = "recent"
    # AI usage charts and spend reports per minute one user may load (the My
    # AI usage page, the report pages, the report API and CSV, the MCP report
    # tool; specivo.core.ai_report_limits). Each one groups and converts a
    # user's or a project's whole usage, so a script cannot loop on them.
    # Administrators, who read the instance report, get the higher budget.
    ai_report_rate_limit_per_minute: int = Field(default=30, ge=1)
    ai_report_rate_limit_admin_per_minute: int = Field(default=120, ge=1)
    # Seconds the My AI usage chart data is kept in Redis per user and
    # filters (refreshed at once when the user's entries change). 0: off.
    ai_usage_chart_cache_seconds: int = Field(default=60, ge=0)

    # CPU seconds one Markdown field may use to render before it is abandoned
    # and shown as plain text; the wall-clock ceiling is 4x this. A backstop:
    # the pre-scan in markdown_budget rejects costly text before rendering.
    # The slowest realistic page measured (250 KB) needs about 0.4 s of CPU
    # on a current laptop and the slowest text the pre-scan admits 0.75 s, so
    # 2 s leaves 5x and 2.7x. CPU time is not inflated by load on the host.
    markdown_render_deadline_seconds: float = Field(default=2.0, gt=0)
    # CPU seconds all the Markdown fields rendered for one request may use
    # together (description, comments, history); later fields are shown as
    # plain text once it is spent. 2.5x the per-field deadline.
    markdown_render_request_budget_seconds: float = Field(default=5.0, gt=0)
    # Both limits above are for the machine they were calibrated on, and are
    # multiplied by how much slower this host renders Markdown, measured once
    # per process at first use (at least 1, at most 20). Set this to use a
    # fixed factor instead, e.g. 1 to turn scaling off.
    markdown_render_speed_factor: float | None = Field(default=None, gt=0)

    # Timeouts
    smtp_timeout: int = 30
    webhook_timeout: int = 30

    # Live updates over WebSockets (``specivo.realtime``). Off: the ticket
    # endpoint answers 404 and browsers poll the notification counts instead.
    realtime_enabled: bool = True
    # Connections one API process accepts; more handshakes are closed with 1013.
    realtime_max_connections: int = Field(default=1000, ge=1)
    # Connections per user; the oldest is closed with 4409 when another opens.
    realtime_max_connections_per_user: int = Field(default=10, ge=1)
    # Sockets per client address that have not authenticated yet.
    realtime_max_unauthenticated_per_ip: int = Field(default=20, ge=1)
    # Subscriptions one connection may hold; more are refused with ``limit``.
    realtime_max_subscriptions: int = Field(default=50, ge=1)
    # Largest inbound message in bytes; a bigger one closes the socket with 4400.
    realtime_max_message_bytes: int = Field(default=4096, ge=256)
    # Inbound messages allowed per window; more close the socket with 4429.
    realtime_inbound_messages: int = Field(default=20, ge=1)
    realtime_inbound_window_seconds: int = Field(default=10, ge=1)
    # Envelopes waiting for one connection; a full queue closes it with 4408.
    realtime_send_queue_size: int = Field(default=100, ge=1)
    # Ticket requests per user and minute; more get 429.
    realtime_ticket_rate_limit_per_minute: int = Field(default=30, ge=1)
    # Seconds between pings; a connection that misses two pongs is closed.
    realtime_heartbeat_seconds: float = Field(default=25.0, gt=0)
    # A subscription's grant older than this is resolved again before delivery.
    realtime_grant_ttl_seconds: float = Field(default=300.0, gt=0)
    # Grant re-resolutions one process runs at once (each holds a database connection).
    realtime_grant_refresh_concurrency: int = Field(default=8, ge=1)

    # Incoming repository webhooks (``/hooks/{provider}/{public_id}/``): the
    # largest body accepted, and requests per minute per integration and, for
    # hook URLs that match no integration, per client address.
    git_hook_max_body_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    git_hook_rate_limit_per_minute: int = Field(default=120, ge=1)
    git_hook_unknown_rate_limit_per_minute: int = Field(default=30, ge=1)
    # New issues one repository integration may mirror per hour; deliveries
    # beyond wait for the next window. Kept in Valkey, so it applies only with
    # RATE_LIMIT_ENABLED on.
    issue_mirror_issues_per_hour: int = Field(default=60, ge=1)
    # The same for new comments on mirrored issues.
    issue_mirror_comments_per_hour: int = Field(default=300, ge=1)

    # AI usage ingest (``/api/v1/ai-usage/ingest``): batches per minute per account.
    ai_usage_ingest_rate_limit_per_minute: int = Field(default=60, ge=1)

    # Chat ingest (``/api/v1/conversation-sources/{id}/``): calls per minute per source.
    conversation_ingest_rate_limit_per_minute: int = Field(default=600, ge=1)

    # Hermes event receiver (``/api/v1/hermes/events/{token}/``): the largest
    # body accepted (a ``post_tool_call`` carries the tool's raw input and
    # result, which are read and dropped), and requests per minute per client
    # address. Hermes treats 413 and 429 as final, so an event over either is lost.
    hermes_event_max_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    hermes_event_rate_limit_per_minute: int = Field(default=600, ge=1)

    # Specivo Speech (``specivo.services.speech``). The webhook receiver
    # (``/api/v1/integrations/speech/webhook/``): the largest body accepted (an
    # event carries a job resource, no content) and requests per minute per
    # client address. The client: the read timeout of an ordinary call, and of
    # an upload or a download (a recording can take minutes to stream).
    # Loopback service addresses are refused unless allowed (a host-run
    # development instance; in the containers loopback is Specivo itself).
    speech_webhook_max_body_bytes: int = Field(default=256 * 1024, ge=1024)
    speech_webhook_rate_limit_per_minute: int = Field(default=600, ge=1)
    speech_request_timeout_seconds: float = Field(default=30.0, gt=0)
    speech_transfer_timeout_seconds: float = Field(default=600.0, gt=0)
    speech_allow_loopback: bool = False

    # SCIM provisioning (``/scim/v2/{provider_slug}/``): the largest request
    # body, requests per minute per provider (and per client address for
    # requests that fail authentication), and the most resources one list
    # response returns (``count`` is capped at it).
    scim_max_body_bytes: int = Field(default=1024 * 1024, ge=1024)
    scim_rate_limit_per_minute: int = Field(default=600, ge=1)
    scim_unauthenticated_rate_limit_per_minute: int = Field(default=30, ge=1)
    scim_max_results: int = Field(default=200, ge=1, le=1000)

    # SSO (OpenID Connect). Providers are configured in the database; these
    # are the instance-wide limits every provider shares.
    # Break-glass: always show the local login form, whatever the
    # "hide local login" / "auto-redirect" settings say.
    sso_force_local_login: bool = False
    # Allow http:// issuers and endpoints. Only for a disposable test IdP.
    sso_allow_insecure_http: bool = False
    # Timeout for each request to an identity provider.
    sso_http_timeout_seconds: float = Field(default=5.0, gt=0)
    # Let the optional exchange rate fetch reach loopback and private networks
    # (a self-hosted Frankfurter on the internal network). Off: only public
    # addresses. Link-local and cloud metadata addresses are refused always.
    # An environment setting on purpose, so the admin UI cannot open it.
    exchange_rate_feed_allow_private_networks: bool = False
    # Through a proxy, let the fetch use a feed host that does not resolve on
    # this server (DNS only behind the proxy). Its address then cannot be
    # checked here: the proxy must enforce egress rules. Off: refused.
    exchange_rate_feed_allow_unresolved_via_proxy: bool = False
    # Leeway for exp / iat / nbf when validating ID and logout tokens.
    # Values above the cap are lowered to it.
    sso_clock_skew_seconds: int = Field(default=60, ge=0)
    # How often a renewed SSO session is re-checked at the IdP, at most, in
    # minutes. Unset: one access-token lifetime (ACCESS_TOKEN_EXPIRE_MINUTES).
    sso_idp_recheck_minutes: int | None = Field(default=None, ge=0)

    @property
    def sso_idp_recheck_interval_minutes(self) -> int:
        """``sso_idp_recheck_minutes``, or the access-token lifetime when unset."""
        if self.sso_idp_recheck_minutes is not None:
            return self.sso_idp_recheck_minutes
        return self.access_token_expire_minutes

    @field_validator("database_url", "database_replica_url")
    @classmethod
    def database_url_for_asyncpg(cls, v: str, info: ValidationInfo) -> str:
        return normalize_database_url(v, setting=(info.field_name or "database_url").upper())

    @field_validator("smtp_message_id_domain")
    @classmethod
    def validate_smtp_message_id_domain(cls, v: str) -> str:
        v = v.strip().lower()
        if v and not is_mail_domain(v):
            raise ValueError(f"SMTP_MESSAGE_ID_DOMAIN: {v!r} is not a plain host name such as mail.example.com")
        return v

    @field_validator("stealth_prefix")
    @classmethod
    def validate_stealth_prefix(cls, v: str) -> str:
        from specivo.core.app_url import normalize_prefix

        return normalize_prefix(v)

    @field_validator("agent_activity_retention_days")
    @classmethod
    def validate_agent_activity_retention(cls, v: int) -> int:
        if 0 < v < _MIN_AGENT_ACTIVITY_RETENTION_DAYS:
            raise ValueError(
                f"AGENT_ACTIVITY_RETENTION_DAYS: {v} is too short; use 0 (keep everything) "
                f"or at least {_MIN_AGENT_ACTIVITY_RETENTION_DAYS} days"
            )
        return v

    @field_validator("search_fts_language")
    @classmethod
    def validate_fts_language(cls, v: str) -> str:
        if v not in _ALLOWED_FTS_LANGUAGES:
            raise ValueError(f"Invalid FTS language {v!r}. Must be one of: {', '.join(sorted(_ALLOWED_FTS_LANGUAGES))}")
        return v

    @field_validator("secret_key")
    @classmethod
    def validate_secret_key_length(cls, v: str) -> str:
        if len(v.encode()) < 32:
            raise ValueError("SECRET_KEY must be at least 32 bytes (64 hex chars recommended)")
        return v

    @model_validator(mode="after")
    def refuse_public_secret_key(self) -> Settings:
        if is_public_secret_key(self.secret_key):
            if self.allow_insecure_secret_key and self.secret_key.strip() in DEV_SECRET_KEYS:
                logging.getLogger(__name__).critical(
                    "ALLOW_INSECURE_SECRET_KEY is set: running with a public development SECRET_KEY. "
                    "Never do this on a stack other people can reach."
                )
                return self
            raise ValueError(
                "SECRET_KEY is a placeholder or a key published in the source code. "
                "Run 'make configure', or set a unique value in .env "
                '(python -c "import secrets; print(secrets.token_hex(64))").'
            )
        return self

    @model_validator(mode="after")
    def refuse_weak_bundled_passwords(self) -> Settings:
        """A URL that names the bundled ``db`` or ``valkey`` needs a strong password in it.

        Your own database or cache server (any other host) is not checked.
        """
        urls = [("DATABASE_URL", self.database_url), ("REDIS_URL", self.redis_url)]
        if self.celery_broker_url:
            urls.append(("CELERY_BROKER_URL", self.celery_broker_url))
        for setting, url in urls:
            hosts, passwords = _hosts_and_passwords(setting, url)
            bundled = [h for h in hosts if h in _BUNDLED_SERVICE_HOSTS]
            weak = [p for p in passwords if is_weak_service_password(p)]
            if not bundled or not weak:
                continue
            host = bundled[0]
            # Only with the whole dev profile (the dev SECRET_KEY), so a production key plus the
            # flag never lets the old `specivo` database password through.
            if (
                self.allow_insecure_secret_key
                and self.secret_key.strip() in DEV_SECRET_KEYS
                and all(p in DEV_SERVICE_PASSWORDS for p in weak)
            ):
                logging.getLogger(__name__).critical(
                    "ALLOW_INSECURE_SECRET_KEY is set: the bundled %s service uses a public development password.", host
                )
                continue
            raise ValueError(
                f"{setting} names the bundled {host} service with no password, a published one or one shorter "
                f"than {MIN_SERVICE_PASSWORD_CHARS} characters. Set a generated password in .env "
                "(run 'make configure'; see 'Upgrading to 0.16.0' in the upgrade guide)."
            )
        return self

    @model_validator(mode="after")
    def mail_in_quota_holds_a_message(self) -> Settings:
        if self.mail_in_storage_quota_mb < self.mail_in_max_message_mb:
            raise ValueError(
                f"MAIL_IN_STORAGE_QUOTA_MB ({self.mail_in_storage_quota_mb}) must be at least "
                f"MAIL_IN_MAX_MESSAGE_MB ({self.mail_in_max_message_mb}): a message the quota cannot hold "
                "would be refused as temporary forever"
            )
        return self

    @model_validator(mode="after")
    def mail_in_log_outlives_raw_mail(self) -> Settings:
        if self.mail_in_log_retention_days < self.mail_in_raw_retention_days:
            raise ValueError(
                f"MAIL_IN_LOG_RETENTION_DAYS ({self.mail_in_log_retention_days}) must be at least "
                f"MAIL_IN_RAW_RETENTION_DAYS ({self.mail_in_raw_retention_days}): the log row is the dedupe record"
            )
        return self

    @field_validator("password_min_length")
    @classmethod
    def validate_password_min_length(cls, v: int) -> int:
        if v < 6:
            raise ValueError("password_min_length must be at least 6")
        return v

    @field_validator("sso_clock_skew_seconds")
    @classmethod
    def cap_sso_clock_skew(cls, v: int) -> int:
        return min(v, SSO_MAX_CLOCK_SKEW_SECONDS)

    @field_validator("legacy_password_hashes_expire_at")
    @classmethod
    def legacy_cutoff_is_aware(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=UTC)
        return v

    @field_validator("trusted_proxies")
    @classmethod
    def validate_trusted_proxies(cls, v: list[str]) -> list[str]:
        import ipaddress

        for cidr in v:
            try:
                ipaddress.ip_network(cidr.strip(), strict=False)
            except ValueError:
                raise ValueError(f"TRUSTED_PROXIES: {cidr!r} is not an IP address or CIDR network") from None
        return [cidr.strip() for cidr in v]

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @field_validator("allowed_hosts", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @model_validator(mode="after")
    def validate_cors_credentials_no_wildcard(self) -> Settings:
        """Reject CORS wildcard origin (``"*"``) when credentials are enabled.

        Browsers ignore ``Access-Control-Allow-Credentials: true`` if the
        origin is ``*``, but this misconfiguration can mask bugs and is a
        security code smell.
        """
        if "*" in self.cors_origins and self.cors_allow_credentials:
            raise ValueError(
                "CORS_ORIGINS contains '*' while CORS_ALLOW_CREDENTIALS is True. "
                "Browsers will reject credentialed requests with a wildcard origin. "
                "Either list explicit origins or set CORS_ALLOW_CREDENTIALS=false."
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
