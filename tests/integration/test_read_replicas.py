"""Read routing through two real engines, with controlled replay samples."""

from __future__ import annotations

import ast
import asyncio
import inspect
import sys
import textwrap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import get_args, get_type_hints
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver.exceptions import ToolError
from redis.exceptions import ConnectionError as ValkeyConnectionError
from sqlalchemy import URL, delete, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.api.v1 import wiki
from specivo.core import database, replica_lag, replica_stickiness
from specivo.core.config import get_settings
from specivo.core.db_settings import get_database_settings
from specivo.core.redis import get_redis
from specivo.mcp import app as mcp_app
from specivo.mcp import server
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.read_replica_tools import READ_REPLICA_TOOLS
from specivo.mcp.register.links import specivo_get_links
from specivo.mcp.register.search import specivo_search
from specivo.mcp.register.wiki import specivo_create_wiki
from specivo.mcp.tools import search as mcp_search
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
    database.watch_replica_errors(engine, lag)
    sessions = async_sessionmaker(engine, sync_session_class=database.ReplicaSession, expire_on_commit=False)
    monkeypatch.setattr(database, "_replica", database.Replica(sessions, lag))
    standby = Standby(engine, lag, tool_engine)
    _replay(monkeypatch, age=60.0, caught_up=True)
    try:
        yield standby
    finally:
        await engine.dispose()


def _replay(monkeypatch: pytest.MonkeyPatch, *, age: float | None, caught_up: bool, same_history: bool = True) -> None:
    monkeypatch.setattr(
        replica_lag,
        "_REPLAY",
        text("SELECT true, CAST(:same_history AS bool), CAST(:age AS float), CAST(:caught_up AS bool)").bindparams(
            same_history=same_history, age=age, caught_up=caught_up
        ),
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


async def test_http_write_pins_only_the_writer_until_expiry(app_client, standby, readers, monkeypatch):
    monkeypatch.setattr(get_database_settings(), "replica_max_lag_seconds", 1.0)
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


async def test_rest_api_key_uses_replica_after_primary_authentication(app_client, standby, readers):
    await _ready(standby)
    with recorded_statements(standby.primary) as primary, recorded_statements(standby.engine) as replica:
        response = await app_client.get(
            f"/api/v1/projects/{readers.project.key}/wiki/", headers={"Authorization": f"Bearer {readers.key}"}
        )
    assert response.status_code == 200, response.text
    assert any("FROM api_keys" in sql for sql in primary), primary
    assert any("FROM wiki_pages" in sql for sql in replica), replica
    assert all("FROM api_keys" not in sql for sql in replica), replica


async def test_eligible_http_route_fails_loudly_on_a_write(app_client, standby, readers, monkeypatch):
    await _ready(standby)

    async def write(db: AsyncSession, _project_id: int):
        await db.execute(text("DELETE FROM wiki_pages WHERE false"))

    monkeypatch.setattr(wiki._service, "list_pages", write)
    with pytest.raises(DBAPIError) as raised:
        await app_client.get(
            f"/api/v1/projects/{readers.project.key}/wiki/", headers=browser_auth_headers(readers.admin)
        )
    assert raised.value.orig.sqlstate == "25006"
    assert standby.lag.status == "ok"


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
    starting = await app_client.get("/health/")
    assert starting.json()["status"] == "degraded"
    assert starting.json()["replica"] == "starting"
    await _ready(standby)
    _replay(monkeypatch, age=0.0, caught_up=True, same_history=False)
    await standby.sample()
    assert standby.lag.status == "unknown"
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


async def test_full_replica_pool_falls_back_without_rejecting(standby, monkeypatch):
    await _ready(standby)
    monkeypatch.setattr(database, "PROBE_TIMEOUT_SECONDS", 0.02)
    async with standby.engine.connect(), AsyncSession(standby.primary) as primary:
        async with database.read_session(primary, "pool-check") as read:
            assert read is primary
    assert standby.lag.status == "ok"
    async with AsyncSession(standby.primary) as primary, database.read_session(primary, "pool-check") as read:
        assert read.bind is standby.engine


async def _refused_read(standby: Standby, monkeypatch: pytest.MonkeyPatch, url: URL) -> None:
    """A read while new connections to the standby (at *url*) are refused: the primary answers it."""
    engine = database._make_engine(url.render_as_string(hide_password=False), 1, 0)
    database.watch_replica_errors(engine, standby.lag)
    sessions = async_sessionmaker(engine, sync_session_class=database.ReplicaSession, expire_on_commit=False)
    monkeypatch.setattr(database, "_replica", database.Replica(sessions, standby.lag))
    try:
        async with AsyncSession(standby.primary) as primary, database.read_session(primary, "refused") as read:
            assert read is primary
            assert await read.scalar(text("SELECT 1")) == 1
    finally:
        await engine.dispose()


async def test_standby_out_of_connections_falls_back_without_rejecting(standby, monkeypatch):
    await _ready(standby)
    role = f"replica_full_{uuid4().hex[:12]}"
    async with standby.primary.begin() as conn:
        await conn.execute(text(f"CREATE ROLE {role} LOGIN CONNECTION LIMIT 0 PASSWORD 'replica-test'"))
    try:
        url = standby.engine.url.set(username=role, password="replica-test")
        await _refused_read(standby, monkeypatch, url)
    finally:
        async with standby.primary.begin() as conn:
            await conn.execute(text(f"DROP ROLE {role}"))
    assert standby.lag.status == "ok"


async def test_standby_that_refuses_the_login_is_rejected_and_the_primary_answers(standby, monkeypatch):
    await _ready(standby)
    await _refused_read(standby, monkeypatch, standby.engine.url.set(database=f"missing_{uuid4().hex[:12]}"))
    assert standby.lag.status == "unreachable"


async def test_probes_connect_anew_beside_the_request_pool(standby, monkeypatch):
    probed = asyncio.get_running_loop().create_future()

    async def run(lag, primary, replica):
        probed.set_result((lag, primary, replica))
        await asyncio.Event().wait()

    monkeypatch.setattr(replica_lag.ReplicaLag, "run", run)
    async with database.replica_lifespan():
        lag, primary, replica = await probed
        requests = database._replica.sessions.kw["bind"]
        assert database._replica.lag is lag
        assert len({id(engine) for engine in (primary, replica, requests)}) == 3
        for engine in (primary, replica):
            pids = set()
            for _ in range(2):
                async with engine.connect() as conn:
                    pids.add(await conn.scalar(text("SELECT pg_backend_pid()")))
            assert len(pids) == 2
    assert database._replica is None


async def test_read_error_rejects_replica_for_following_requests(standby):
    await _ready(standby)
    async with AsyncSession(standby.primary) as primary, database.read_session(primary, "conflict") as read:
        assert read.bind is standby.engine
        with pytest.raises(DBAPIError) as raised:
            await read.execute(text("DO $$ BEGIN RAISE SQLSTATE '40001'; END $$"))
        assert raised.value.orig.sqlstate == "40001"
    assert standby.lag.status == "unreachable"
    async with AsyncSession(standby.primary) as primary, database.read_session(primary, "conflict") as read:
        assert read is primary


async def test_mcp_on_behalf_of_write_pins_key_and_person(app_client, standby, readers):
    await _ready(standby)
    token = mcp_raw_key_var.set(readers.key)
    try:
        ref = f"wiki:{readers.project.key}/replica-observation"
        with recorded_statements(standby.engine) as replica, pytest.raises(ToolError, match="not found"):
            await specivo_get_links(ref)
        assert any("FROM projects" in sql for sql in replica), replica

        # The tool write is tracked after the authenticating savepoint.
        await specivo_create_wiki(readers.project.key, "Replica observation", "A test page")
        redis = await get_redis()
        key_pin = replica_stickiness.api_key_pin(readers.key_id)
        person_pin = replica_stickiness.user_pin(readers.member.id)
        assert await redis.exists(key_pin, person_pin) == 2
        assert await redis.ttl(person_pin) in {9, 10}
        assert not await _wiki(app_client, standby, readers.project, readers.member, 200)
        with recorded_statements(standby.engine) as replica:
            result = await specivo_get_links(ref)
        assert "replica-observation" in result
        assert not replica
        await redis.delete(key_pin)
        with recorded_statements(standby.engine) as replica:
            await specivo_get_links(ref)
        assert not replica
        await redis.delete(person_pin)
        with recorded_statements(standby.primary) as primary, recorded_statements(standby.engine) as replica:
            result = await specivo_get_links(ref)
        assert "replica-observation" in result
        assert any("FROM wiki_pages" in sql for sql in replica)
        assert any("INSERT INTO security_audit_logs" in sql for sql in primary)
        assert all("INSERT INTO security_audit_logs" not in sql for sql in replica)
        assert not await redis.exists(replica_stickiness.api_key_pin(readers.key_id))
    finally:
        mcp_raw_key_var.reset(token)


async def test_mcp_search_bookkeeping_leaves_the_following_search_eligible(standby, readers):
    await _ready(standby)
    token = mcp_raw_key_var.set(readers.key)
    try:
        for _ in range(2):
            with recorded_statements(standby.primary) as primary, recorded_statements(standby.engine) as replica:
                result = await specivo_search("release planning", project_key=readers.project.key, mode="keyword")
            assert "Search results" in result
            assert any("FROM projects" in sql for sql in replica)
            assert any("INSERT INTO security_audit_logs" in sql for sql in primary)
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


def _replica_calls(fn) -> bool:
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id == "read_session" or any(k.arg == "replica_read" for k in node.keywords):
            return True
    return False


async def test_mcp_registry_matches_registered_replica_calls():
    # Follow the separate search read stage as well as direct session routing.
    marked = set()
    for tool in await server.mcp.list_tools():
        fn = server.mcp._tool_manager.get_tool(tool.name).fn
        if _replica_calls(fn) or (tool.name == "specivo_search" and _replica_calls(mcp_search._search)):
            marked.add(tool.name)
            # A tool without a selector always reads there, so it must not write at all.
            selector, _reads = READ_REPLICA_TOOLS[tool.name]
            assert selector or tool.annotations.read_only_hint, tool.name
    assert marked == READ_REPLICA_TOOLS.keys()


class RoutingObserved(BaseException):
    """Stop after selecting a session, before running the operation."""


def _tool_calls(name, project_key):
    fn = server.mcp._tool_manager.get_tool(name).fn
    selector, reads = READ_REPLICA_TOOLS[name]
    values = {
        "project_key": project_key,
        "ref": f"meeting:{project_key}/1",
        "refs": [f"{project_key}-1"],
        "series_id": 1,
        "query": "release planning",
    }
    kwargs = {
        key: values[key]
        for key, par in inspect.signature(fn).parameters.items()
        if par.default is par.empty and key != selector
    }
    if not selector:
        assert "op" not in inspect.signature(fn).parameters
        yield fn, kwargs, True
        return
    operations = get_args(get_type_hints(fn)[selector])
    assert reads <= set(operations)
    for operation in operations:
        yield fn, {**kwargs, selector: operation}, operation in reads


@pytest.mark.parametrize("name", READ_REPLICA_TOOLS)
async def test_mcp_every_operation_chooses_the_expected_session(name, standby, readers, monkeypatch):
    await _ready(standby)
    primary = AsyncSession(standby.primary, expire_on_commit=False)
    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: lambda: primary)

    async def observe_search(db, *_args):
        assert db.bind is standby.engine
        raise RoutingObserved

    monkeypatch.setattr(mcp_search.search_projects, "resolve", observe_search)
    token = mcp_raw_key_var.set(readers.key)
    try:
        for fn, kwargs, on_replica in _tool_calls(name, readers.project.key):
            await _observe_tool_call(fn, kwargs, on_replica, primary, standby, monkeypatch)
    finally:
        mcp_raw_key_var.reset(token)
        await primary.close()


async def _observe_tool_call(fn, kwargs, on_replica, primary, standby, monkeypatch):
    want_search = fn.__name__ == "specivo_search"

    @asynccontextmanager
    async def observe(**options):
        assert replica_stickiness._WATCH not in primary.info
        async with mcp_app._get_session_and_user(**options) as pair:
            assert pair[0].bind is (standby.engine if on_replica and not want_search else standby.primary)
            if want_search:
                yield pair
            else:
                raise RoutingObserved

    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[fn.__module__], "_get_session_and_user", observe)
        with pytest.raises(RoutingObserved):
            await fn(**kwargs)
    assert replica_stickiness._WATCH not in primary.info
