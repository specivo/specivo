"""End to end over Redis: an event published by one process reaches a socket through the broker.

Serial: the realtime channel of the test Redis is shared by every worker.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.realtime.events import Audience, LiveEvent, project_topic
from specivo.realtime.publisher import publish_now
from specivo.testing.conftest_base import _test_app
from specivo.testing.ws import realtime_runtime, ws_connect
from tests.factories.project import ProjectFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def test_event_and_revocation_travel_through_redis(client: AsyncClient, db_session: AsyncSession):
    admin = AdminUserFactory.build(login="rwb_admin", email="rwb_admin@example.com")
    project = ProjectFactory.build(key="RWB", name="Realtime broker", identifier="rwb", is_public=False)
    db_session.add_all([admin, project])
    await db_session.commit()

    async with realtime_runtime(_test_app, with_broker=True) as runtime:
        assert runtime.broker is not None
        resp = await client.post("/api/v1/auth/login/", json={"login": admin.login, "password": TEST_PASSWORD})
        access = resp.json()["access_token"]
        client.cookies.clear()
        resp = await client.post("/api/v1/realtime/ticket/", headers={"Authorization": f"Bearer {access}"})
        ticket = resp.json()["ticket"]
        async with ws_connect(_test_app) as ws:
            await ws.send_json({"v": 1, "type": "auth", "payload": {"ticket": ticket, "versions": [1]}})
            await ws.receive_type("ready")
            await ws.send_json({"v": 1, "type": "subscribe", "payload": {"topic": "project:RWB"}})
            assert "reason" not in (await ws.receive_type("subscribed"))["payload"]

            event = LiveEvent(
                "issue.updated",
                topics=(project_topic(project.id),),
                payload={"issue_id": 1, "project_id": project.id},
                audience=Audience(project_id=project.id, user_ids=[admin.id]),
            )
            await publish_now(event)
            received = await ws.receive_type("issue.updated")
            assert received["id"] == event.id

            # Signing out publishes control.session_revoked through Redis too.
            resp = await client.post("/api/v1/auth/logout/", headers={"Authorization": f"Bearer {access}"})
            assert resp.status_code == 200
            assert await ws.wait_closed() == 4401
