"""Text with a NUL character, which PostgreSQL stores neither as text nor in ``jsonb``: 422 ``invalid_text``."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DbSession
from specivo.core.exceptions import AppError, app_error_handler, database_error_handler
from specivo.models.client import Client
from specivo.testing.no_ai import AiGuard
from tests.integration.client_world import CLIENTS, build_client_world
from tests.integration.meeting_world import World, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_client_world(db_session, "UST")


async def test_a_post_with_a_nul_stores_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    count = select(func.count()).select_from(Client)
    before = await db_session.scalar(count)
    body = {"name": "Quayside", "notes": "Berth\x00four", "projects": [{"key": world.project.key}]}
    with caplog.at_level("WARNING", logger="specivo.core.exceptions"):
        resp = await call(client, world, "admin", "POST", CLIENTS, json=body)
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "invalid_text"), resp.text
    assert "Berth" not in resp.text
    assert await db_session.scalar(count) == before
    # The log says where, and nothing of what was sent.
    [record] = [r for r in caplog.records if r.name == "specivo.core.exceptions"]
    assert record.getMessage() == "Text that cannot be stored: POST /clients/"
    assert record.exc_info is None


@pytest.mark.usefixtures("tool_engine")
async def test_a_nul_inside_jsonb_is_refused_too() -> None:
    """There the character is an escape, which PostgreSQL refuses with another SQLSTATE (22P05)."""
    app = FastAPI()
    app.add_exception_handler(DBAPIError, database_error_handler)
    app.add_exception_handler(AppError, app_error_handler)  # type: ignore[arg-type]

    @app.post("/api/v1/keep/")
    async def keep(request: Request, db: DbSession) -> None:
        await db.execute(text("SELECT CAST(:value AS jsonb) ->> 'name'"), {"value": (await request.body()).decode()})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/v1/keep/", json={"name": "Quayside"})).status_code == 200
        resp = await client.post("/api/v1/keep/", json={"name": "Quay\x00side"})
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (422, "invalid_text"), resp.text
