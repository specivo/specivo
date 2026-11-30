"""The database check against the real test database, and on the admin dashboard."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.postgres_support import REQUIRED_EXTENSIONS, pgvector_supported
from specivo.services.db_preflight import run_preflight

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def test_test_database_passes_the_check(db_session: AsyncSession):
    conn = await db_session.connection()
    report = await run_preflight(conn, try_create=True)

    version = (await db_session.execute(text("SHOW server_version"))).scalar_one()
    assert report.ok, [f.message for f in report.findings]
    assert report.errors == ()
    assert report.pg_version == version.split()[0]
    assert report.pgvector_version is not None and pgvector_supported(report.pgvector_version)
    assert set(report.facts.extensions) == set(REQUIRED_EXTENSIONS)
    # The caller's transaction is still usable afterwards.
    assert (await db_session.execute(text("SELECT 1"))).scalar_one() == 1


async def test_admin_dashboard_shows_the_database_versions(admin_client: AsyncClient, db_session: AsyncSession):
    version = (await db_session.execute(text("SHOW server_version"))).scalar_one().split()[0]
    pgvector = (
        await db_session.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
    ).scalar_one()

    resp = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})

    assert resp.status_code == 200
    assert 'data-testid="admin-database-card"' in resp.text
    assert f"PostgreSQL {version}" in resp.text
    assert f"pgvector {pgvector}" in resp.text


async def test_dashboard_says_so_when_the_check_cannot_run(admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch):
    from sqlalchemy.exc import DBAPIError

    import specivo.web.pages.admin as admin_pages

    async def broken(conn, **kwargs):
        raise DBAPIError("SELECT", None, Exception("could not open extension control file"))

    monkeypatch.setattr(admin_pages, "run_preflight", broken)

    resp = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})

    assert resp.status_code == 200
    assert 'data-testid="admin-database-unknown"' in resp.text
    assert "Total Users" in resp.text


@pytest.mark.serial
async def test_trial_creates_nothing_and_keeps_the_callers_work(db_session: AsyncSession):
    """A missing extension is tried in a savepoint: the caller's own work survives, the extension does not."""
    await db_session.execute(text("DROP EXTENSION pg_trgm CASCADE"))
    await db_session.execute(text("CREATE TEMP TABLE preflight_marker (v int) ON COMMIT DROP"))
    await db_session.execute(text("INSERT INTO preflight_marker VALUES (1)"))

    report = await run_preflight(await db_session.connection(), try_create=True)

    trgm = report.facts.extensions["pg_trgm"]
    assert trgm.create_tried and trgm.create_error is None and trgm.created_version
    assert report.ok
    assert (await db_session.execute(text("SELECT v FROM preflight_marker"))).scalar_one() == 1
    gone = await db_session.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'"))
    assert gone.first() is None
