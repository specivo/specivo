"""Fan-out over the real test Redis: two hubs share events, and a reconnected subscriber sends resync.

Serial: Redis pub/sub channels are shared by every database number, so these
tests would see each other's messages under xdist.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import redis.asyncio as aioredis
from sqlalchemy import text

from specivo.realtime.broker import Broker
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic
from specivo.realtime.hub import Hub, HubLimits
from specivo.realtime.publisher import RedisPublisher, publish, publish_now, set_publisher
from specivo.realtime.topics import Grant, Refusal, TopicRef
from specivo.services.private_note_access import NoteGrant
from specivo.tasks._async import task_session

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]

PROJECT = 41


class FakeConnection:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: Any) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        pass

    def types(self) -> list[str]:
        return [m["type"] for m in self.sent]


class AllowAll:
    async def authorise(self, user_id: int, ref: TopicRef) -> Grant | Refusal:
        return Grant(
            project_topic(PROJECT), PROJECT, False, "all", NoteGrant.OWN, datetime.now(UTC), False, None, None, None
        )

    async def reauthorise(self, user_id: int, grant: Grant) -> Grant | Refusal:
        # A fresh read, as the real authoriser gives: a reconnect marks every grant stale.
        return replace(grant, resolved_at=datetime.now(UTC))


async def wait_until(condition: Callable[[], bool]) -> None:
    """Poll *condition* for up to 5 seconds."""
    for _ in range(250):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


@pytest.fixture
async def redis_publisher():
    previous = set_publisher(RedisPublisher())
    yield
    set_publisher(previous)


@pytest.fixture
async def hubs():
    """Two hubs, as in two API processes, each with its own broker."""
    pairs = []
    for _ in range(2):
        hub = Hub(authoriser=AllowAll(), limits=HubLimits())
        broker = Broker(hub.dispatch, hub.resync_all, backoff_initial=0.05, backoff_max=0.2)
        await broker.start()
        pairs.append((hub, broker))
    for _, broker in pairs:
        await asyncio.wait_for(broker.connected.wait(), 5)
    yield pairs
    for hub, broker in pairs:
        await broker.stop()
        await hub.close()


def _event() -> LiveEvent:
    return LiveEvent(
        MessageType.ISSUE_UPDATED,
        (project_topic(PROJECT), issue_topic(7)),
        {"issue_id": 7},
        Audience(project_id=PROJECT),
    )


async def _subscribed(hub: Hub, user_id: int) -> FakeConnection:
    conn = FakeConnection()
    await hub.subscribe(hub.register(conn, user_id=user_id, session_id="s"), "project:RTX")
    return conn


async def test_two_hubs_receive_the_same_event(hubs, redis_publisher):
    (hub_a, _), (hub_b, _) = hubs
    on_a = await _subscribed(hub_a, 1)
    on_b = await _subscribed(hub_b, 2)
    event = _event()

    await publish_now(event)

    await wait_until(lambda: len(on_a.sent) == 2 and len(on_b.sent) == 2)
    assert on_a.sent[1]["id"] == on_b.sent[1]["id"] == event.id
    assert on_a.sent[1]["topic"] == "project:RTX"
    assert on_a.sent[1]["payload"] == {"issue_id": 7}


async def test_committed_session_reaches_the_hubs(hubs, redis_publisher):
    (hub_a, _), _ = hubs
    conn = await _subscribed(hub_a, 1)
    event = _event()

    async with task_session() as session:
        await session.execute(text("SELECT 1"))
        publish(session, event)
        await session.commit()

    await wait_until(lambda: len(conn.sent) == 2)
    assert conn.sent[1]["id"] == event.id


async def test_resync_after_the_subscriber_reconnects(hubs):
    (hub_a, broker_a), (hub_b, broker_b) = hubs
    conn_a = await _subscribed(hub_a, 1)
    conn_b = await _subscribed(hub_b, 2)

    admin = aioredis.from_url(os.environ["REDIS_URL"])
    try:
        killed = await admin.client_kill_filter(_type="pubsub")
    finally:
        await admin.aclose()
    assert killed >= 2

    await wait_until(lambda: broker_a.reconnects >= 1 and broker_b.reconnects >= 1)
    await wait_until(lambda: "resync" in conn_a.types() and "resync" in conn_b.types())
    assert conn_a.types()[-1] == "resync"
    assert "topic" not in conn_a.sent[-1]

    # Still subscribed after the reconnect.
    previous = set_publisher(RedisPublisher())
    try:
        await publish_now(_event())
    finally:
        set_publisher(previous)
    await wait_until(lambda: conn_a.types()[-1] == "issue.updated" and conn_b.types()[-1] == "issue.updated")


async def test_broker_ignores_garbage(hubs):
    (hub_a, _), _ = hubs
    conn = await _subscribed(hub_a, 1)
    client = aioredis.from_url(os.environ["REDIS_URL"])
    try:
        await client.publish("specivo:rt:v1", "not json")
        await client.publish("specivo:rt:v1", "[1, 2]")
        await client.publish("specivo:rt:v1", '{"topics": 5}')
    finally:
        await client.aclose()
    await wait_until(lambda: hub_a.counters["malformed"] == 1)
    assert conn.types() == ["subscribed"]


async def test_first_connect_after_failures_resyncs_the_hub():
    """Sockets can register while Redis is still unreachable; the late first connect must resync them."""
    hub = Hub(authoriser=AllowAll(), limits=HubLimits())
    broker = Broker(
        hub.dispatch, hub.resync_all, redis_url="redis://localhost:1/0", backoff_initial=0.05, backoff_max=0.1
    )
    conn = FakeConnection()
    hub.register(conn, user_id=1, session_id="s")
    await broker.start()
    try:
        await asyncio.sleep(0.2)
        assert not broker.connected.is_set()
        broker.redis_url = os.environ["REDIS_URL"]
        await wait_until(broker.connected.is_set)
        await wait_until(lambda: conn.types() == ["resync"])
        assert broker.reconnects == 1
    finally:
        await broker.stop()
        await hub.close()
