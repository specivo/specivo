"""Shared test fixtures for Specivo and its plugins.

Provides the core test infrastructure: engine, connection, session,
and HTTP client fixtures using transaction-rollback isolation.

Usage in tests/conftest.py::

    from specivo.testing.conftest_base import *  # noqa: F401, F403
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Select
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# Test env — ensure critical vars are set even if .env isn't loaded.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://specivo:specivo@localhost:5433/specivo_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6380/0")

# Each xdist worker gets its own Redis database. Redis is flushed after every
# test, and on a shared database one worker's flush would wipe another worker's
# rate-limit counters and JWT blocklist entries in the middle of a test.
# Database 0 stays with single-process runs; workers share 1-15 round robin.
_xdist_worker = os.environ.get("PYTEST_XDIST_WORKER", "")
if _xdist_worker.startswith("gw") and _xdist_worker[2:].isdigit():
    from urllib.parse import urlsplit, urlunsplit

    _redis_db = 1 + int(_xdist_worker[2:]) % 15
    os.environ["REDIS_URL"] = urlunsplit(urlsplit(os.environ["REDIS_URL"])._replace(path=f"/{_redis_db}"))
# Meeting media uploads keep a free-space reserve; tests must not depend on the host's free disk
# (tests/integration/test_meeting_media_limits.py turns it on where it is tested).
os.environ.setdefault("MEETING_MEDIA_MIN_FREE_GB", "0")
# Tests name their dates, which must not expire as the calendar moves on. Retention's own tests set these.
os.environ.setdefault("CONVERSATION_RETENTION_CHAT_MONTHS", "0")
os.environ.setdefault("CONVERSATION_RETENTION_EMAIL_MONTHS", "0")
os.environ.setdefault("SECRET_KEY", "dev-secret-key-minimum-32-bytes-for-hs256-signing")
os.environ.setdefault("ALLOW_INSECURE_SECRET_KEY", "true")
os.environ["DEBUG"] = "false"  # Always disable debug in tests (Makefile exports .env)
# Test users sign in through the real login endpoint on every client fixture; bcrypt at
# the production cost (12) is ~0.2 s per sign-in, which dominated the runtime of the suite.
# 4 is bcrypt's minimum. Tests that care about the cost set bcrypt_rounds themselves.
os.environ.setdefault("BCRYPT_ROUNDS", "4")

# Default to core-only mode (no plugins). Plugin repos set INSTALLED_PLUGINS
# in their own conftest.py *before* importing this module.
os.environ.setdefault("INSTALLED_PLUGINS", "[]")

from specivo.core.config import get_settings  # noqa: E402
from specivo.core.database import get_db  # noqa: E402
from specivo.main import create_app  # noqa: E402

# Clear lru_cache so get_settings() picks up our env vars above
get_settings.cache_clear()

TEST_DB_URL = get_settings().database_url


@asynccontextmanager
async def _test_lifespan(app: FastAPI):  # noqa: ARG001
    """No-op lifespan — skip eager DB/Redis checks in tests."""
    yield


def fixture_login(base: str) -> str:
    """The login of a fixture user (``auth_client``, ``admin_client``, ``agent_client``): one per xdist worker.

    Each test holds its fixture user's row, uncommitted, until its transaction
    ends. With one login for every worker, a test inserting it waits for the
    same row on another worker; a ``vector_storage`` test does that while it
    holds its table locks (``tests/conftest.py``), and a neighbour holding the
    row and writing content to those tables then closes a deadlock. A login
    (and so an email) of each worker's own leaves nothing to wait for.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    return f"{base}_{worker}" if worker else base


def _create_test_app() -> FastAPI:
    """Create a FastAPI app with no-op lifespan for testing."""
    test_app = create_app()
    test_app.router.lifespan_context = _test_lifespan
    return test_app


# Single test app instance — lifespan won't eagerly connect to DB/Redis.
_test_app = _create_test_app()


# ---------------------------------------------------------------------------
# Engine (per-test to avoid event-loop issues)
# ---------------------------------------------------------------------------


_active_audit_rows: _AuditRowTracker | None = None


def own_audit_row_ids() -> list[int]:
    """Ids of the audit rows the running test has inserted so far.

    Rows of other xdist workers, and rows an earlier or killed run left in the table, are not in it.
    Only rows inserted through the ORM are seen (every production write path is); a Core or bulk
    insert is not. Raises outside a test that uses ``db_engine`` (``db_session`` and the clients do).
    """
    if _active_audit_rows is None:
        raise RuntimeError("own audit rows are only tracked in a test that uses the db_engine fixture")
    return list(_active_audit_rows.ids)


def only_own_audit_rows[T: Select](stmt: T) -> T:
    """Restrict a ``select`` on ``SecurityAuditLog`` to the rows the running test inserted.

    Use it for every audit read that is not already pinned to something the test made up (its own
    user, project or resource). A read of *all* rows of an event type, or a before/after count of the
    table, sees the rows other workers write at the same time. The id list is taken when the
    statement is built, so flush a row the test just added before building the query.
    """
    from specivo.models.security_audit import SecurityAuditLog

    return stmt.where(SecurityAuditLog.id.in_(own_audit_row_ids()))


class _AuditRowTracker:
    """Record the id of every security audit row a test inserts, so it can delete exactly those.

    Audit rows are committed on connections of their own, so the test's rollback does not remove
    them. Deleting *all* audit rows would also wipe the rows of a test running at that moment on
    another xdist worker. The listener is process-wide; tests of one worker run one at a time.
    """

    def __init__(self) -> None:
        from specivo.models.security_audit import SecurityAuditLog

        global _active_audit_rows
        self._model = SecurityAuditLog
        self.ids: list[int] = []
        sa_event.listen(self._model, "after_insert", self._record)
        _active_audit_rows = self

    def _record(self, _mapper, _connection, target) -> None:
        self.ids.append(target.id)

    async def delete(self, engine: AsyncEngine) -> None:
        """Detach the listener and delete the recorded rows (and nothing else)."""
        from sqlalchemy import text as _text

        global _active_audit_rows
        sa_event.remove(self._model, "after_insert", self._record)
        if _active_audit_rows is self:
            _active_audit_rows = None
        if not self.ids:
            return
        try:
            async with engine.begin() as conn:
                await conn.execute(_text("DELETE FROM security_audit_logs WHERE id = ANY(:ids)"), {"ids": self.ids})
        except Exception:  # noqa: BLE001, S110
            pass


@pytest_asyncio.fixture
async def db_engine(request: pytest.FixtureRequest) -> AsyncGenerator[AsyncEngine]:
    """Per-test async engine on pytest's event loop.

    It fails the test at teardown when a statement it sent joined schema
    ``conv`` with core outside the allow-list (:mod:`specivo.testing.cross_schema_guard`).
    """
    from specivo.core.database import _register_ltree_codec
    from specivo.testing import cross_schema_guard

    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)

    @sa_event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, connection_record):  # noqa: ARG001
        dbapi_connection.run_async(_register_ltree_codec)

    opted_out = request.node.get_closest_marker(cross_schema_guard.OPT_OUT_MARKER) is not None
    guarded = cross_schema_guard.enabled() and not opted_out
    crossed = cross_schema_guard.install(engine) if guarded else []
    audit_rows = _AuditRowTracker()
    try:
        yield engine
    finally:
        try:
            await audit_rows.delete(engine)
        finally:
            # Disposing the pool leaves compiled statements on the engine, which
            # can outlive the test through SQLAlchemy's event and execution objects.
            engine.clear_compiled_cache()
            await engine.dispose()
    if crossed:
        pytest.fail(cross_schema_guard.report(crossed), pytrace=False)


@contextmanager
def global_engine_on(engine: AsyncEngine) -> Iterator[None]:
    """Point the process-global database engine at ``engine`` for the block.

    Code that opens its own sessions (the MCP tool calls, API key resolution,
    anything reached through ``create_app()``) uses the global engine from
    ``specivo.core.database``. Left alone, that engine is created by whichever
    test touches it first and stays bound to that test's event loop, so the
    next test fails with "Event loop is closed" or "attached to a different
    loop". The previous engine is restored on exit, and the Redis-backed MCP
    session store is dropped on both sides so it never holds a client from
    another loop.
    """
    from specivo.core import database
    from specivo.mcp.session_store import reset_mcp_session_store

    saved = database._engine
    database.set_engine(engine)
    reset_mcp_session_store()
    try:
        yield
    finally:
        reset_mcp_session_store()
        database._engine = saved
        database._session_factory = None


@pytest.fixture
def pinned_lookup_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep the process-local lookup cache from expiring in the middle of a test.

    ``specivo.core.lookup_cache`` keeps its copy for ``TTL_SECONDS`` and a worker
    carries it from test to test. When it runs out between a warm-up request and a
    counted one, the counted request reads the four lookup tables again (four extra
    statements), so a test comparing statement counts of a page flakes. Use it
    (``pytest.mark.usefixtures("pinned_lookup_cache")``) in any test that counts or
    compares the SQL statements of a request path reading cached lookups. The cache
    starts empty, so the warm-up fills it, and never expires; a test that changes a
    lookup table still calls ``invalidate_lookups()`` itself. It is emptied again at
    teardown, so no copy leaks into the next test.

    The external images policy, read once per worker by the middleware of every
    request, is pinned the same way: blocked, as a test database has it.
    """
    from specivo.core import lookup_cache
    from specivo.services import external_images

    lookup_cache.invalidate_lookups()
    monkeypatch.setattr(lookup_cache, "TTL_SECONDS", float("inf"))
    external_images.keep_policy(external_images.BLOCKED, float("inf"))
    try:
        yield
    finally:
        lookup_cache.invalidate_lookups()
        external_images.invalidate_policy()


@pytest.fixture
def tool_engine(db_engine: AsyncEngine) -> Iterator[AsyncEngine]:
    """Run code that opens its own DB sessions on this test's engine and loop.

    Use it (``pytest.mark.usefixtures("tool_engine")``) in any test that goes
    through ``create_app()``, the MCP ``Client`` or the MCP HTTP transport, or
    that calls a helper opening its own session. See ``global_engine_on``.
    """
    with global_engine_on(db_engine):
        yield db_engine


# ---------------------------------------------------------------------------
# Connection + transaction (the core of rollback isolation)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _test_connection(db_engine: AsyncEngine) -> AsyncGenerator[AsyncConnection]:
    """Per-test connection with a transaction that will be rolled back."""
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        yield conn
        await transaction.rollback()


# ---------------------------------------------------------------------------
# Session (for direct DB access in tests)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db_session(_test_connection: AsyncConnection) -> AsyncGenerator[AsyncSession]:
    """Per-test session bound to the rollback connection.

    The connection is already inside a savepoint, so the session (in the
    default ``conservative_savepoint`` join mode) runs each of its
    transactions in a savepoint of its own: ``session.commit()`` releases
    that savepoint and the outer transaction stays open. Test code can call
    ``commit()`` freely (and data is visible within the same connection),
    service code can use ``begin_nested()`` as in production, and everything
    is rolled back after the test.
    """
    await _test_connection.begin_nested()

    session = AsyncSession(bind=_test_connection, expire_on_commit=False)

    yield session
    await session.close()

    # Security audit rows committed on independent connections are deleted by the
    # ``db_engine`` fixture, and only the ones this test wrote.

    # Read windows of the REST request audit live in the process; drop them with the rows.
    try:
        from specivo.core.api_audit import _reset_for_tests as _reset_api_audit

        _reset_api_audit()
    except Exception:  # noqa: BLE001, S110
        pass

    # Flush Redis state between tests
    try:
        import specivo.core.redis as _redis_module

        _redis_module._redis = None

        import redis.asyncio as aioredis

        r = aioredis.from_url(os.environ["REDIS_URL"])
        await r.flushdb()
        await r.aclose()
    except Exception:  # noqa: BLE001, S110
        pass


# ---------------------------------------------------------------------------
# Live events
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_realtime_redis():
    """Keep committed live events away from Redis unless a test asks for them (autouse where imported).

    The services queue live events on every issue change, and the rollback
    fixture's ``commit()`` dispatches them, so without this every such test
    would publish on the shared test Redis. A ``RecordingPublisher`` takes
    them instead and nothing reads it. ``realtime_recorder`` and a test that
    installs a ``RedisPublisher`` itself (``set_publisher``) replace it for
    their own duration.
    """
    from specivo.realtime.publisher import RecordingPublisher, set_publisher

    previous = set_publisher(RecordingPublisher())
    try:
        yield
    finally:
        set_publisher(previous)


@pytest.fixture(autouse=True)
def _no_notification_mail_queue():
    """Keep notification mail off the Celery broker unless a test patches the task itself (autouse where imported).

    The notification writer hands every committed mention, assignment or
    reply that reaches someone to ``deliver_notification_emails`` after
    commit, and the rollback fixture's ``commit()`` triggers that, so without
    this such tests would push tasks to the shared test Redis. Mail sent by
    other code goes through ``send_notification_email.delay``. A test that
    patches either itself takes precedence inside its patch.
    """
    from unittest.mock import MagicMock, patch

    from specivo.services.notification_email import wait_for_hand_offs

    with (
        patch("specivo.tasks.notifications.send_notification_email.delay", MagicMock()),
        patch("specivo.tasks.notifications.deliver_notification_emails.delay", MagicMock()),
    ):
        try:
            yield
        finally:
            # The hand-off runs on a thread: let it finish while the patch is still in place.
            wait_for_hand_offs()


@pytest.fixture(autouse=True)
def _no_inbound_mail_queue():
    """Keep inbound mail processing off the Celery broker (autouse where imported).

    ``accept()`` hands every stored message to ``process_inbound_message``
    after commit, and the rollback fixture's ``commit()`` triggers that. The
    task's ``apply_async`` is a ``MagicMock`` for the test (yielded, so a test
    can read its calls after ``wait_for_hand_offs()``); tests run the pipeline
    on their own session instead (``specivo.testing.inbound_mail``).
    """
    from unittest.mock import MagicMock, patch

    from specivo.services.inbound_mail.hand_off import wait_for_hand_offs

    with patch("specivo.tasks.inbound_mail.process_inbound_message.apply_async", MagicMock()) as handoff:
        try:
            yield handoff
        finally:
            wait_for_hand_offs()


@pytest.fixture
def mail_in_storage(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``MAIL_IN_STORAGE_DIR`` at a fresh directory for the test; yields it (not created yet)."""
    directory = tmp_path_factory.mktemp("mail_in") / "store"
    monkeypatch.setattr(get_settings(), "mail_in_storage_dir", str(directory))
    return directory


@pytest.fixture(autouse=True)
def _no_agent_session_rebuild_queue():
    """Keep agent session rebuilds off the Celery broker (autouse where imported).

    Usage and activity writes queue ``rebuild_agent_work_sessions`` after
    commit, and the rollback fixture's ``commit()`` triggers that. The task's
    ``apply_async`` is a ``MagicMock`` for the test (yielded, so a test can
    read its calls after ``wait_for_hand_offs()``); the hand-off runs on a
    thread and is awaited before the patch ends.
    """
    from unittest.mock import MagicMock, patch

    from specivo.services.agent_work_session_rebuilds import wait_for_hand_offs

    mock = MagicMock()
    with patch("specivo.tasks.agent_sessions.rebuild_agent_work_sessions.apply_async", mock):
        try:
            yield mock
        finally:
            wait_for_hand_offs()


@pytest.fixture(autouse=True)
def _unhurried_api_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the API audit take as long as it needs in a test (autouse where imported).

    The audit middleware writes its rows after the response through ``get_db``,
    which the client fixtures point at the test's own connection. Its timeouts
    cancel the statement they interrupt, and on that shared connection the rest
    of the test then fails with "invalid savepoint transaction" (a real install
    gives the audit a pooled connection of its own, which is discarded). A busy
    CI runner can stall a statement for longer than the product's 2 s, so the
    limits are raised here; no test depends on them.
    """
    from specivo.core import api_audit

    monkeypatch.setattr(api_audit, "AUDIT_TIMEOUT_SECONDS", 60)
    monkeypatch.setattr(api_audit, "WRITE_TIMEOUT_SECONDS", 60)


@pytest.fixture(autouse=True)
def _no_glossary_rematch_queue():
    """Keep glossary rematches off the Celery broker (autouse where imported).

    A glossary write queues ``rematch_glossary`` after commit. The task's
    ``apply_async`` is a ``MagicMock`` for the test (yielded, so a test can
    read the projects it was queued for).
    """
    from unittest.mock import MagicMock, patch

    mock = MagicMock()
    with patch("specivo.tasks.glossary.rematch_glossary.apply_async", mock):
        yield mock


@pytest.fixture(autouse=True)
def _fresh_external_images_policy() -> Iterator[None]:
    """Start and end every test without a worker copy of the external images policy (autouse where imported).

    A save keeps the new policy in the process (``keep_policy``); without this
    an allowlist saved by one test would show in the pages of the next.
    """
    from specivo.services.external_images import invalidate_policy

    invalidate_policy()
    yield
    invalidate_policy()


@pytest.fixture
def realtime_recorder():
    """Record live events instead of publishing them to Redis.

    Installs a ``RecordingPublisher`` (``specivo.realtime.publisher``) for the
    test and restores the previous publisher afterwards. Events queued with
    ``publish`` land in ``recorder.pending`` when the session commits;
    ``recorder.flush()`` stands in for the send and returns them.
    ``publish_now`` records straight into ``recorder.published``.
    """
    from specivo.realtime.publisher import RecordingPublisher, set_publisher

    recorder = RecordingPublisher()
    previous = set_publisher(recorder)
    try:
        yield recorder
    finally:
        set_publisher(previous)


# ---------------------------------------------------------------------------
# HTTP clients
# ---------------------------------------------------------------------------


def _make_test_get_db(connection: AsyncConnection):
    """Create a get_db override that uses the test connection.

    Each call yields a NEW session on the same connection (same transaction).
    This ensures the app sees all data written by the test fixtures.
    """

    async def _override() -> AsyncGenerator[AsyncSession]:
        await connection.begin_nested()
        session = AsyncSession(bind=connection, expire_on_commit=False)
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    return _override


@pytest_asyncio.fixture
async def client(
    db_engine: AsyncEngine,
    _test_connection: AsyncConnection,
    db_session: AsyncSession,  # noqa: ARG001
) -> AsyncGenerator[AsyncClient]:
    """Async HTTP client (unauthenticated).

    Injects the test connection so get_db() returns sessions on the
    same transaction as db_session.
    """
    from specivo.core.database import set_engine

    set_engine(db_engine)
    _test_app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)

    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    _test_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def unauth_client(db_engine: AsyncEngine) -> AsyncGenerator[AsyncClient]:  # noqa: ARG001
    """HTTP client with no DB override — for testing public endpoints.

    ``db_engine`` is requested only for its audit-row tracking: the app still writes
    audit rows (failed logins, reset requests) through its own engine, and those must
    be deleted after the test like any other test's rows.
    """
    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# ---------------------------------------------------------------------------
# Authenticated client fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def auth_client(
    db_engine: AsyncEngine,  # noqa: ARG001
    _test_connection: AsyncConnection,
    db_session: AsyncSession,
) -> AsyncGenerator[AsyncClient]:
    """Client pre-authenticated as a regular active user via JWT.

    Creates a user, logs in via the API, and attaches the resulting
    ``Authorization: Bearer <token>`` header to all subsequent requests.

    The fixture also exposes the logged-in user via ``auth_client.state.user``.
    """
    from specivo.testing.factories.user import TEST_PASSWORD, UserFactory

    _test_app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)

    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        user = UserFactory.build(login=fixture_login("auth_fixture_user"), status="active")
        db_session.add(user)
        await db_session.flush()

        resp = await ac.post(
            "/api/v1/auth/login/",
            json={"login": user.login, "password": TEST_PASSWORD},
        )
        assert resp.status_code == 200, f"auth_client login failed: {resp.text}"  # noqa: S101
        token = resp.json()["access_token"]

        ac.headers["Authorization"] = f"Bearer {token}"
        ac.state = type("_State", (), {"user": user, "token": token})()  # type: ignore[attr-defined]

        yield ac

    _test_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def admin_client(
    db_engine: AsyncEngine,  # noqa: ARG001
    _test_connection: AsyncConnection,
    db_session: AsyncSession,
) -> AsyncGenerator[AsyncClient]:
    """Client pre-authenticated as an admin user via JWT."""
    from specivo.testing.factories.user import TEST_PASSWORD, AdminUserFactory

    _test_app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)

    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        user = AdminUserFactory.build(login=fixture_login("admin_fixture_user"), status="active")
        db_session.add(user)
        await db_session.flush()

        resp = await ac.post(
            "/api/v1/auth/login/",
            json={"login": user.login, "password": TEST_PASSWORD},
        )
        assert resp.status_code == 200, f"admin_client login failed: {resp.text}"  # noqa: S101
        token = resp.json()["access_token"]

        ac.headers["Authorization"] = f"Bearer {token}"
        ac.state = type("_State", (), {"user": user, "token": token})()  # type: ignore[attr-defined]

        yield ac

    _test_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def admin_browser_client(
    db_engine: AsyncEngine,  # noqa: ARG001
    _test_connection: AsyncConnection,
    db_session: AsyncSession,
) -> AsyncGenerator[AsyncClient]:
    """Client signed in as an admin user the way a browser is (``specivo.testing.browser_client``).

    It holds the session cookies and the browser binding and sends the CSRF
    token, so it passes the session-only admin actions, which refuse
    ``admin_client``'s Bearer login token. Exposes ``state.user`` and ``state.token``.
    """
    from specivo.testing.browser_client import BROWSER_BASE_URL, sign_in_browser
    from specivo.testing.factories.user import AdminUserFactory

    _test_app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)

    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url=BROWSER_BASE_URL) as ac:
        user = AdminUserFactory.build(login=fixture_login("admin_browser_fixture_user"), status="active")
        db_session.add(user)
        await db_session.flush()

        token = await sign_in_browser(ac, user.login)
        ac.state = type("_State", (), {"user": user, "token": token})()  # type: ignore[attr-defined]

        yield ac

    _test_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def agent_client(
    db_engine: AsyncEngine,  # noqa: ARG001
    _test_connection: AsyncConnection,
    db_session: AsyncSession,
) -> AsyncGenerator[AsyncClient]:
    """Client pre-authenticated as a service account via API key."""
    from specivo.services.api_key_service import ApiKeyService
    from specivo.testing.factories.user import ServiceAccountFactory

    _test_app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)

    transport = ASGITransport(app=_test_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        user = ServiceAccountFactory.build(login=fixture_login("agent_fixture_user"), status="active")
        db_session.add(user)
        await db_session.flush()

        service = ApiKeyService()
        _key, raw_key = await service.create_key(
            session=db_session,
            user_id=user.id,
            name="fixture-agent-key",
        )
        await db_session.flush()

        ac.headers["Authorization"] = f"Bearer {raw_key}"
        ac.state = type("_State", (), {"user": user, "raw_key": raw_key})()  # type: ignore[attr-defined]

        yield ac

    _test_app.dependency_overrides.clear()
