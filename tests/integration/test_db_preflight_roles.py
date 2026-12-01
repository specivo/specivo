"""The database check on a fresh database, as a role that may or may not create extensions.

Creates a throwaway database and login role on the test server (the test user
is the server's superuser), so it runs serially and cleans up after itself.
"""

from __future__ import annotations

import asyncio
import os
import secrets

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.cli import db_check
from specivo.services.db_preflight import FindingCode

pytestmark = [pytest.mark.integration, pytest.mark.serial]


def _admin_url() -> URL:
    return make_url(os.environ["DATABASE_URL"])


async def _admin(sql: str, database: str | None = None) -> list[tuple]:
    url = _admin_url() if database is None else _admin_url().set(database=database)
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql))
            return [tuple(r) for r in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


@pytest.fixture
def fresh_database():
    """A new, empty database and a login role that owns nothing; dropped afterwards."""
    suffix = secrets.token_hex(4)
    role, password, database = f"preflight_role_{suffix}", secrets.token_hex(12), f"preflight_db_{suffix}"
    url = _admin_url().set(username=role, password=password, database=database)
    try:
        asyncio.run(_admin(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
        asyncio.run(_admin(f"CREATE DATABASE {database}"))
        yield role, database, url.render_as_string(hide_password=False)
    finally:
        asyncio.run(_admin(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)"))
        asyncio.run(_admin(f"DROP ROLE IF EXISTS {role}"))


def test_role_without_create_rights_is_refused_for_every_extension(fresh_database):
    role, database, url = fresh_database

    report = asyncio.run(db_check.check(url))

    assert not report.ok
    codes = {f.params["extension"]: f.code for f in report.errors}
    assert codes == dict.fromkeys(("vector", "pg_trgm", "btree_gist", "ltree"), FindingCode.EXTENSION_CANNOT_CREATE)
    assert all("permission denied" in f.params["error"] for f in report.errors)
    assert db_check.main(["--database-url", url]) == db_check.EXIT_REFUSED
    # The trial left nothing behind.
    assert asyncio.run(_admin("SELECT extname FROM pg_extension ORDER BY 1", database)) == [("plpgsql",)]


def test_database_owner_can_create_the_trusted_extensions(fresh_database):
    role, database, url = fresh_database
    asyncio.run(_admin(f"ALTER DATABASE {database} OWNER TO {role}"))
    vector_trusted = asyncio.run(
        _admin(
            "SELECT 1 FROM pg_available_extension_versions v JOIN pg_available_extensions e "
            "ON e.name = v.name AND e.default_version = v.version WHERE v.name = 'vector' AND v.trusted"
        )
    )

    report = asyncio.run(db_check.check(url))

    refused = {f.params["extension"] for f in report.errors}
    assert refused == (set() if vector_trusted else {"vector"})
    assert report.pgvector_version is None
    assert report.pgvector_available_version is not None
    assert asyncio.run(_admin("SELECT extname FROM pg_extension ORDER BY 1", database)) == [("plpgsql",)]


def test_cli_against_the_test_database_exits_zero():
    assert db_check.main(["--database-url", os.environ["DATABASE_URL"]]) == db_check.EXIT_OK
