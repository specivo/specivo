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
