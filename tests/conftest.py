"""Shared test fixtures for specivo-core.

Uses a real PostgreSQL instance (docker-compose.test.yml on port 5433).

Isolation strategy: **transaction rollback** (not TRUNCATE).

Each test runs inside a top-level transaction that is rolled back after
the test completes. This is much faster than TRUNCATE (~1ms vs ~300ms
per test) because no DDL or data destruction occurs.

All fixtures are defined in specivo.testing.conftest_base and re-exported
here so pytest discovers them automatically.

The suite runs without plugins.
"""

import os
import re
import sys
import urllib.request

import pytest
import pytest_asyncio

from specivo.testing.conftest_base import (  # noqa: F401
    _create_test_app,
    _fresh_external_images_policy,
    _make_test_get_db,
    _no_agent_session_rebuild_queue,
    _no_glossary_rematch_queue,
    _no_inbound_mail_queue,
    _no_notification_mail_queue,
    _no_realtime_redis,
    _test_connection,
    _test_lifespan,
    _unhurried_api_audit,
    admin_browser_client,
    admin_client,
    agent_client,
    auth_client,
    client,
    db_engine,
    db_session,
    mail_in_storage,
    pinned_lookup_cache,
    realtime_recorder,
    tool_engine,
    unauth_client,
)
from specivo.testing.no_ai import no_ai_instance  # noqa: F401
from specivo.testing.oidc_mock import mock_idp  # noqa: F401
from specivo.testing.sso import sso_login, sso_provider  # noqa: F401

# ---------------------------------------------------------------------------
# Auto-skip tests whose dependencies are absent
# ---------------------------------------------------------------------------

# The disposable OIDC IdP (tests/fixtures/sso/docker-compose.yml) is also started on
# demand. Its discovery document is fetched once at collection time, and only
# when an ``sso_idp`` test was collected.
# Media tools run in a Linux sandbox (seccomp, Landlock, prlimit). A development host without one
# (macOS) runs them without it in tests; on Linux the sandbox is always used, and tested.
if sys.platform != "linux":
    os.environ.setdefault("MEDIA_ALLOW_UNSANDBOXED", "true")

_SSO_TEST_ISSUER = os.environ.get("SSO_TEST_ISSUER", "http://localhost:8033/realms/specivo-test")


def _issuer_is_up(issuer: str, timeout: float = 1.0) -> bool:
    """Whether the issuer serves its OpenID discovery document."""
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # fixed http(s) test URL
            return bool(response.status == 200)
    except OSError, ValueError:
        return False


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip tests whose dependencies are absent, and queue the AI usage tests.

    ``sso_idp`` needs the disposable IdP, which is started on demand. The AI
    usage tests get ``_ai_tests_lock`` first, and the ``vector_storage`` tests
    ``_vector_tests_lock`` (see below).
    """
    has_sso_idp = any(item.get_closest_marker("sso_idp") for item in items) and _issuer_is_up(_SSO_TEST_ISSUER)
    skip_sso_idp = pytest.mark.skip(
        reason=f"SSO test IdP is not serving {_SSO_TEST_ISSUER} (start it with: make sso-idp-up)"
    )
    for item in items:
        if not has_sso_idp and item.get_closest_marker("sso_idp"):
            item.add_marker(skip_sso_idp)
        names = getattr(item, "fixturenames", None)
        if names is not None and _AI_TEST_MODULE.match(item.path.name) and "db_session" in names:
            names.insert(0, "_ai_tests_lock")
        if names is not None and item.get_closest_marker("vector_storage") and "db_session" in names:
            names.insert(0, "_vector_tests_lock")


@pytest.fixture(autouse=True)
def _restore_plugin_manager():
    """Restore the global PluginManager singleton after each test.

    Integration tests that create custom apps (core-only, full-stack) via
    ``create_app()`` overwrite ``specivo.main._plugin_manager``. This fixture
    ensures it is restored so subsequent tests that use the default test app
    see the plugin manager they expect.
    """
    import specivo.main as _main_mod

    original_pm = _main_mod._plugin_manager
    yield
    _main_mod._plugin_manager = original_pm


# ---------------------------------------------------------------------------
# AI usage tests across xdist workers
# ---------------------------------------------------------------------------
#
# The AI usage modules build overlapping worlds: the same invented prices
# (provider "testlab", which the exclusion constraint
# ex_ai_model_prices_no_overlap makes concurrent transactions wait on) and
# some fixed role names. Each test holds its transaction open until it ends,
# so two workers running such modules wait on each other's rows, and the
# waits form cycles that Postgres breaks with a deadlock error. Their tests
# take one transaction-scoped advisory lock first, before any fixture writes:
# they queue behind each other instead; every other test is unaffected.

_AI_TESTS_LOCK = 0x5A1_9E1CE  # an arbitrary key, the same in every worker
_AI_TEST_MODULE = re.compile(r"^test_(mcp_)?ai_")


@pytest_asyncio.fixture
async def _ai_tests_lock(db_session) -> None:  # noqa: F811 - the re-exported fixture
    from sqlalchemy import text

    await db_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _AI_TESTS_LOCK})


# ---------------------------------------------------------------------------
# Tests that create vector storage
# ---------------------------------------------------------------------------
#
# Creating a model's partitions locks the tables their foreign keys point at
# against writes until the test's transaction ends (tests/integration/vector_storage.py).
# The tests of modules marked ``vector_storage`` take this lock before any
# fixture writes, so they queue behind each other instead of deadlocking.
# They then take the tables partition creation locks, still before any write
# (see lock_vector_tables). Every partition they create, through the test
# helpers or through product code (the seed, a backfill), waits for those
# tables up to the test lock timeout: a test on another worker may write to
# them for longer than the product's 10 s.


@pytest_asyncio.fixture
async def _vector_tests_lock(db_session, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - the re-exported fixture
    from sqlalchemy import text

    from specivo.core import vector_partitions
    from tests.integration.vector_storage import TEST_LOCK_TIMEOUT, VECTOR_TESTS_LOCK, lock_vector_tables

    await db_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": VECTOR_TESTS_LOCK})
    await lock_vector_tables(db_session)
    monkeypatch.setattr(vector_partitions, "LOCK_TIMEOUT", TEST_LOCK_TIMEOUT)


@pytest.fixture(autouse=True)
def _forget_usable_mcp_keys():
    """Each test starts with the MCP transport's cache of usable keys empty."""
    from specivo.mcp import auth as mcp_auth

    mcp_auth._usable_keys.clear()
    yield
    mcp_auth._usable_keys.clear()
