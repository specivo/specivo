"""Shared helpers of the credential broker tests: an app with the (unmounted) router, users, systems, clients."""

from __future__ import annotations

import contextlib
import functools
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.api.v1.admin.credentials import router as credentials_router
from specivo.core.database import get_db
from specivo.models.credential import ExternalSystem
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.credential_broker_service import CredentialBrokerService
from specivo.testing.conftest_base import _create_test_app, _make_test_get_db
from tests.factories.user import TEST_PASSWORD, AdminUserFactory

broker = CredentialBrokerService()


@functools.cache
def _app() -> FastAPI:
    """The test app with the (otherwise unmounted) credential broker router."""
    app = _create_test_app()
    app.include_router(credentials_router, prefix="/api/v1")
    return app


async def make_user(db: AsyncSession, factory: Any, login: str) -> User:
    user = factory.build(login=login, status="active")
    db.add(user)
    await db.flush()
    return user


async def make_system(db: AsyncSession, name: str = "extsys-gitlab") -> ExternalSystem:
    system = ExternalSystem(system_type="gitlab", name=name, config={"url": "https://git.example"})
    db.add(system)
    await db.flush()
    return system


@pytest_asyncio.fixture
async def broker_app(
    db_engine: AsyncEngine, _test_connection: AsyncConnection, db_session: AsyncSession
) -> AsyncGenerator[FastAPI]:
    from specivo.core.database import set_engine

    app = _app()
    set_engine(db_engine)
    app.dependency_overrides[get_db] = _make_test_get_db(_test_connection)
    yield app
    app.dependency_overrides.clear()


@contextlib.asynccontextmanager
async def client_for(
    app: FastAPI, db: AsyncSession, user: User | None, *, api_key: bool = False, project_key: str | None = None
) -> AsyncIterator[AsyncClient]:
    """A client for *user*: signed in with a session (JWT), or with an API key, or anonymous."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        if user is not None and api_key:
            scopes = {"projects": [project_key]} if project_key is not None else None
            _, raw = await ApiKeyService().create_key(db, user_id=user.id, name="extsys-automation", scopes=scopes)
            await db.flush()
            client.headers["Authorization"] = f"Bearer {raw}"
        elif user is not None:
            resp = await client.post("/api/v1/auth/login/", json={"login": user.login, "password": TEST_PASSWORD})
            assert resp.status_code == 200, resp.text
            client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield client


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    return await make_user(db_session, AdminUserFactory, "extsys_admin")


@pytest_asyncio.fixture
async def admin_http(broker_app: FastAPI, db_session: AsyncSession, admin: User) -> AsyncGenerator[AsyncClient]:
    async with client_for(broker_app, db_session, admin) as client:
        yield client
