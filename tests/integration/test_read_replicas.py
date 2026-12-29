"""Read routing through two real engines, with controlled replay samples."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver.exceptions import ToolError
from redis.exceptions import ConnectionError as ValkeyConnectionError
from sqlalchemy import delete, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core import database, replica_lag, replica_stickiness
from specivo.core.config import get_settings
from specivo.core.db_settings import get_database_settings
from specivo.core.redis import get_redis
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.links import specivo_get_links
from specivo.mcp.register.wiki import specivo_create_wiki
from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.browser_client import browser_auth_headers
from specivo.testing.conftest_base import _test_app
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, ServiceAccountFactory, UserFactory
from tests.integration.test_commit_before_response import _effective_routes

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@dataclass
class Standby:
    engine: AsyncEngine
    lag: replica_lag.ReplicaLag
    primary: AsyncEngine

    async def sample(self) -> None:
        await self.lag.check(self.primary, self.engine)


@pytest.fixture
async def standby(tool_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Standby]:
    settings = get_settings()
    monkeypatch.setattr(settings, "database_replica_url", settings.database_url)
    monkeypatch.setattr(get_database_settings(), "replica_sticky_seconds", 1)
    monkeypatch.setattr(replica_stickiness, "_primary_until", 0.0)

    engine = database._make_engine(settings.database_replica_url, 1, 0)
    lag = replica_lag.ReplicaLag(max_lag=10)
    sessions = async_sessionmaker(engine, sync_session_class=database.ReplicaSession, expire_on_commit=False)
    monkeypatch.setattr(database, "_replica", database.Replica(sessions, lag))
    standby = Standby(engine, lag, tool_engine)
    _replay(monkeypatch, age=60.0, caught_up=True)
    try:
        yield standby
    finally:
        await engine.dispose()


def _replay(monkeypatch: pytest.MonkeyPatch, *, age: float | None, caught_up: bool) -> None:
    monkeypatch.setattr(
        replica_lag,
        "_REPLAY",
        text("SELECT true, CAST(:age AS float), CAST(:caught_up AS bool)").bindparams(age=age, caught_up=caught_up),
    )


async def _ready(standby: Standby) -> None:
    await standby.sample()
    assert standby.lag.status == "recovering"
    await standby.sample()
    assert standby.lag.status == "ok"


@dataclass(frozen=True)
class Readers:
    admin: User
    member: User
    project: Project
    key_id: int
    key: str


@pytest.fixture
async def readers(standby: Standby) -> AsyncIterator[Readers]:
    make_session = async_sessionmaker(standby.primary, expire_on_commit=False)
    async with make_session() as db:
        admin, member = AdminUserFactory.build(), UserFactory.build()
        project = ProjectFactory.build(modules=("wiki",))
        role = Role(name=f"{project.key} reader", permissions=["view_wiki", "manage_wiki"], builtin=0)
        db.add_all([admin, member, project, role])
        await db.flush()
        agent = ServiceAccountFactory.build(works_for_id=member.id)
        db.add(agent)
        await db.flush()
        for user in (member, agent):
            membership = Member(user_id=user.id, project_id=project.id)
            db.add(membership)
            await db.flush()
            db.add(MemberRole(member_id=membership.id, role_id=role.id))
        api_key, raw_key = await ApiKeyService().create_key(db, agent.id, "Replica agent")
        await db.commit()
        try:
            yield Readers(admin, member, project, api_key.id, raw_key)
        finally:
            await db.execute(delete(Project).where(Project.id == project.id))
            await db.execute(delete(Role).where(Role.id == role.id))
            await db.execute(delete(User).where(User.id.in_([admin.id, member.id, agent.id])))
            await db.commit()


@pytest.fixture
async def app_client(standby: Standby) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_test_app), base_url="https://test") as client:
        yield client


async def _wiki(client: AsyncClient, standby: Standby, project: Project, user: User, status: int) -> bool:
    with recorded_statements(standby.primary) as primary, recorded_statements(standby.engine) as replica:
        response = await client.get(f"/api/v1/projects/{project.key}/wiki/", headers=browser_auth_headers(user))
    assert response.status_code == status, response.text
    assert any("FROM users" in sql for sql in primary), primary
    assert all("FROM users" not in sql for sql in replica), replica
    assert any("FROM projects" in sql for sql in (replica or primary))
    return bool(replica)


async def test_http_write_pins_only_the_writer_until_expiry(app_client, standby, readers):
    await _ready(standby)
    assert await _wiki(app_client, standby, readers.project, readers.admin, 200)
    headers = browser_auth_headers(readers.admin)
    response = await app_client.delete(
        f"/api/v1/projects/{readers.project.key}/members/user/{readers.member.id}/", headers=headers
    )
    assert response.status_code == 204, response.text

    redis = await get_redis()
    pin = replica_stickiness.user_pin(readers.admin.id)
    assert await redis.exists(pin)
    assert not await _wiki(app_client, standby, readers.project, readers.admin, 200)
    # This database has already replayed the removal. The member reads the
    # replica and is denied even though the administrator's pin is still live.
    assert await _wiki(app_client, standby, readers.project, readers.member, 404)
    await asyncio.sleep(1.05)
    assert not await redis.exists(pin)
    assert await _wiki(app_client, standby, readers.project, readers.admin, 200)


async def test_web_get_that_creates_wiki_home_stays_on_primary(app_client, standby, readers):
    await _ready(standby)
    headers = browser_auth_headers(readers.admin)
    base = f"/projects/{readers.project.key}/wiki/"
    with recorded_statements(standby.engine) as replica:
        response = await app_client.get(base, headers=headers)
        assert response.status_code == 302
        assert response.headers["location"].endswith("/wiki/home/")
        redis = await get_redis()
        assert await redis.exists(replica_stickiness.user_pin(readers.admin.id))
        response = await app_client.get(base + "pages/", headers=headers)
        assert response.status_code == 200 and "Home" in response.text
    assert not replica


async def test_real_probe_treats_a_primary_as_unknown(tool_engine):
    # The unmodified PostgreSQL query must accept the primary's LSN over
    # asyncpg. A writable server answers the probe but cannot serve as a standby.
    lag = replica_lag.ReplicaLag(max_lag=10)
    await lag.check(tool_engine, tool_engine)
    assert lag.status == "unknown"


async def test_lag_failure_recovery_and_health(app_client, standby, readers, monkeypatch):
    await _ready(standby)
    _replay(monkeypatch, age=None, caught_up=True)
    await standby.sample()
    assert standby.lag.status == "unknown"
    _replay(monkeypatch, age=25.0, caught_up=False)
    await standby.sample()
    assert not await _wiki(app_client, standby, readers.project, readers.admin, 200)
    response = await app_client.get("/health/")
    assert response.status_code == 200 and response.json()["replica"] == "lagging"

    monkeypatch.setattr(replica_lag, "_REPLAY", text("SELECT * FROM missing_replica_probe_test"))
    await standby.sample()
    response = await app_client.get("/health/")
    assert response.status_code == 200 and response.json()["replica"] == "unreachable"
    assert not await _wiki(app_client, standby, readers.project, readers.admin, 200)

    _replay(monkeypatch, age=3600.0, caught_up=True)
    await standby.sample()
    assert not await _wiki(app_client, standby, readers.project, readers.admin, 200)
    await standby.sample()
    assert await _wiki(app_client, standby, readers.project, readers.admin, 200)

    async def offline():
        raise ValkeyConnectionError("Valkey unavailable")

    monkeypatch.setattr(replica_stickiness, "get_redis", offline)
    assert not await _wiki(app_client, standby, readers.project, readers.admin, 200)


async def test_postgres_enforces_read_only_and_request_timeout(standby):
    await _ready(standby)
    from specivo.core.statement_timeout import RequestClass, request_class, timeout_ms

    key = replica_stickiness.user_pin(0)
    with request_class(RequestClass.READ):
        await _check_read_only(standby, key, timeout_ms(RequestClass.READ))


async def _check_read_only(standby: Standby, key: str, milliseconds: int) -> None:
    async with AsyncSession(standby.primary) as primary, database.read_session(primary, key) as read:
        assert read.bind is standby.engine
        assert await read.scalar(text("SHOW transaction_read_only")) == "on"
        assert await read.scalar(text("SELECT current_setting('statement_timeout')::interval")) == (
            timedelta(milliseconds=milliseconds)
        )
        with pytest.raises(DBAPIError) as raised:
            await read.execute(text("DELETE FROM users WHERE false"))
        assert raised.value.orig.sqlstate == "25006"


async def test_mcp_on_behalf_of_write_pins_the_key(standby, readers):
    await _ready(standby)
    token = mcp_raw_key_var.set(readers.key)
    try:
        ref = f"wiki:{readers.project.key}/replica-observation"
        with recorded_statements(standby.engine) as replica, pytest.raises(ToolError, match="not found"):
            await specivo_get_links(ref)
        assert any("FROM projects" in sql for sql in replica), replica

        # A tool write is tracked after the authenticating savepoint, and
        # marked for the key rather than the person the service account serves.
        await specivo_create_wiki(readers.project.key, "Replica observation", "A test page")
        redis = await get_redis()
        assert await redis.exists(replica_stickiness.api_key_pin(readers.key_id))
        assert not await redis.exists(replica_stickiness.user_pin(readers.member.id))
        with recorded_statements(standby.engine) as replica:
            result = await specivo_get_links(ref)
        assert "replica-observation" in result
        assert not replica
        await redis.delete(replica_stickiness.api_key_pin(readers.key_id))
        with recorded_statements(standby.primary) as primary, recorded_statements(standby.engine) as replica:
            result = await specivo_get_links(ref)
        assert "replica-observation" in result
        assert any("FROM wiki_pages" in sql for sql in replica)
        assert any("INSERT INTO security_audit_logs" in sql for sql in primary)
        assert all("INSERT INTO security_audit_logs" not in sql for sql in replica)
        assert not await redis.exists(replica_stickiness.api_key_pin(readers.key_id))
    finally:
        mcp_raw_key_var.reset(token)


async def test_registry_matches_get_dependencies():
    from specivo.core.read_replica_routes import READ_REPLICA_ROUTES
    from tests.integration.test_commit_before_response import _uses_session

    def read_dependencies(dependant):
        for sub in dependant.dependencies:
            if sub.call is database.get_read_db:
                yield sub
            yield from read_dependencies(sub)

    marked = set()
    for route in _effective_routes(_test_app.routes):
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        reads = list(read_dependencies(dependant))
        if reads:
            assert route.methods == {"GET"}
            assert all(dep.scope == "function" and _uses_session(dep) for dep in reads)
            marked.add(f"{dependant.call.__module__}.{dependant.call.__name__}")
    assert marked == READ_REPLICA_ROUTES
    assert "specivo.api.v1.conversations.get_chat" not in marked  # chat history import progress
