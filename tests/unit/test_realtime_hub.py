"""The realtime hub with fake connections and a fake authoriser: routing, limits, back-pressure, control."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from specivo.realtime.envelope import Envelope, MessageType
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic, user_topic
from specivo.realtime.hub import Hub, HubAtCapacity, HubLimits, UnknownConnection
from specivo.realtime.topics import Grant, Refusal, TopicRef
from specivo.services.private_note_access import NoteGrant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.unit]

ALICE = 1
BOB = 2
ACME = 10  # project id of ACME
SECRET = 20  # project id of SECRET


class FakeConnection:
    def __init__(self, *, blocked: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed_with: int | None = None
        self.gate = asyncio.Event()
        if not blocked:
            self.gate.set()

    async def send_json(self, data: Any) -> None:
        await self.gate.wait()
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed_with = code

    def types(self) -> list[str]:
        return [m["type"] for m in self.sent]

    def events(self) -> list[dict[str, Any]]:
        return [m for m in self.sent if "." in m["type"]]


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class FakeAuthoriser:
    """ACME (id 10) is visible to everyone with visibility ``all``; SECRET (20) to nobody; ACME-1 is issue 100."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.visibility: dict[int, str] = {}
        self.revoked: set[int] = set()
        self.works_for: dict[int, int] = {}
        self.admins: set[int] = set()
        self.reauthorised = 0

    def _grant(self, user_id: int, topic: str, project_id: int) -> Grant:
        return Grant(
            topic=topic,
            project_id=project_id,
            is_admin=user_id in self.admins,
            visibility=self.visibility.get(user_id, "all"),  # type: ignore[arg-type]
            note_grant=NoteGrant.OWN,
            resolved_at=self.clock(),
            is_agent=user_id in self.works_for,
            works_for_id=self.works_for.get(user_id),
            person_id=None,
            person_visibility=None,
        )

    async def authorise(self, user_id: int, ref: TopicRef) -> Grant | Refusal:
        if user_id in self.revoked:
            return Refusal("not_found")
        if ref.name == "project:ACME":
            return self._grant(user_id, project_topic(ACME), ACME)
        if ref.name in ("issue:ACME-1", "issue:OLD-1"):
            return self._grant(user_id, issue_topic(100), ACME)
        return Refusal("not_found")

    async def reauthorise(self, user_id: int, grant: Grant) -> Grant | Refusal:
        self.reauthorised += 1
        if user_id in self.revoked:
            return Refusal("forbidden")
        return self._grant(user_id, grant.topic, grant.project_id)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def authoriser(clock) -> FakeAuthoriser:
    return FakeAuthoriser(clock)


def make_hub(authoriser, clock, **limits) -> Hub:
    return Hub(authoriser=authoriser, limits=HubLimits(**limits), now=clock)


@pytest.fixture
async def hub(authoriser, clock):
    h = make_hub(authoriser, clock)
    yield h
    await h.close()


async def settle(hub: Hub) -> None:
    """Let writer tasks drain their queues."""
    for _ in range(20):
        await asyncio.sleep(0)
    await hub.wait_idle()
    for _ in range(20):
        await asyncio.sleep(0)


def issue_event(issue_id: int = 100, *, project_id: int = ACME, private: bool = False, users=(ALICE,), **payload):
    return LiveEvent(
        MessageType.ISSUE_UPDATED,
        (project_topic(project_id), issue_topic(issue_id)),
        {"issue_id": issue_id, **payload},
        Audience(project_id=project_id, is_private=private, user_ids=users),
    ).to_channel_message()


class TestRegistration:
    async def test_register_and_unregister(self, hub):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s1")
        assert hub.connection_count == 1
        assert hub.connections_of(ALICE) == [cid]
        await hub.unregister(cid)
        assert hub.connection_count == 0
        assert conn.closed_with is None
        await hub.unregister(cid)  # twice is harmless

    async def test_process_limit_refuses_new_connections(self, authoriser, clock):
        hub = make_hub(authoriser, clock, max_connections=2)
        hub.register(FakeConnection(), user_id=ALICE, session_id="a")
        hub.register(FakeConnection(), user_id=BOB, session_id="b")
        with pytest.raises(HubAtCapacity):
            hub.register(FakeConnection(), user_id=BOB, session_id="b")
        await hub.close()

    async def test_user_limit_replaces_the_oldest(self, authoriser, clock):
        hub = make_hub(authoriser, clock, max_connections_per_user=2)
        first, second, third = FakeConnection(), FakeConnection(), FakeConnection()
        c1 = hub.register(first, user_id=ALICE, session_id="s")
        c2 = hub.register(second, user_id=ALICE, session_id="s")
        c3 = hub.register(third, user_id=ALICE, session_id="s")
        await settle(hub)
        assert first.closed_with == 4409
        assert second.closed_with is None
        assert hub.connections_of(ALICE) == [c2, c3]
        with pytest.raises(UnknownConnection):
            hub.send(c1, Envelope(MessageType.PING))
        await hub.close()

    async def test_close_shuts_every_connection(self, authoriser, clock):
        hub = make_hub(authoriser, clock)
        conns = [FakeConnection() for _ in range(3)]
        for i, conn in enumerate(conns):
            hub.register(conn, user_id=i, session_id=None)
        await hub.close()
        assert [c.closed_with for c in conns] == [1001, 1001, 1001]
        assert hub.connection_count == 0


class TestSubscribe:
    async def test_subscribe_replies_and_routes_by_id(self, hub):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        result = await hub.subscribe(cid, "project:acme")
        assert result.ok
        hub.dispatch(issue_event())
        await settle(hub)
        assert conn.sent[0]["type"] == "subscribed"
        assert conn.sent[0]["payload"] == {"topic": "project:acme"}
        assert conn.events()[0]["topic"] == "project:acme"
        assert conn.events()[0]["payload"]["issue_id"] == 100

    async def test_unknown_and_hidden_are_both_not_found(self, hub):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        hidden = await hub.subscribe(cid, "project:SECRET")
        unknown = await hub.subscribe(cid, "project:NOPE")
        malformed = await hub.subscribe(cid, "wiki:ACME")
        assert (hidden.reason, unknown.reason, malformed.reason) == ("not_found", "not_found", "not_found")
        await settle(hub)
        assert [m["payload"]["reason"] for m in conn.sent] == ["not_found"] * 3

    async def test_subscription_limit(self, authoriser, clock):
        hub = make_hub(authoriser, clock, max_subscriptions=1)
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        assert (await hub.subscribe(cid, "project:ACME")).ok
        assert (await hub.subscribe(cid, "project:ACME")).ok  # already held, not counted twice
        refused = await hub.subscribe(cid, "issue:ACME-1")
        assert refused.reason == "limit"
        await hub.close()

    async def test_two_keys_for_one_target_share_a_subscription(self, hub):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "issue:ACME-1")
        await hub.subscribe(cid, "issue:OLD-1")
        assert hub.subscription_count() == 1
        hub.dispatch(issue_event())
        await settle(hub)
        assert len(conn.events()) == 1

    async def test_unsubscribe_stops_delivery(self, hub):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "project:ACME")
        assert hub.unsubscribe(cid, "project:ACME") is True
        assert hub.unsubscribe(cid, "project:ACME") is False
        hub.dispatch(issue_event())
        await settle(hub)
        assert conn.types() == ["subscribed", "unsubscribed", "unsubscribed"]


class TestRouting:
    async def test_only_matching_topics_are_delivered(self, hub):
        on_project, on_issue, idle = FakeConnection(), FakeConnection(), FakeConnection()
        await hub.subscribe(hub.register(on_project, user_id=ALICE, session_id="a"), "project:ACME")
        await hub.subscribe(hub.register(on_issue, user_id=BOB, session_id="b"), "issue:ACME-1")
        hub.register(idle, user_id=3, session_id="c")
        hub.dispatch(issue_event(issue_id=101, users=(ALICE, BOB)))
        await settle(hub)
        assert len(on_project.events()) == 1
        assert on_issue.events() == []
        assert idle.sent == []

    async def test_same_event_id_everywhere(self, hub):
        a, b = FakeConnection(), FakeConnection()
        await hub.subscribe(hub.register(a, user_id=ALICE, session_id="a"), "project:ACME")
        await hub.subscribe(hub.register(b, user_id=BOB, session_id="b"), "issue:ACME-1")
        message = issue_event(users=(ALICE, BOB))
        hub.dispatch(message)
        await settle(hub)
        assert a.events()[0]["id"] == b.events()[0]["id"] == message["id"]
        assert "topics" not in a.events()[0] and "audience" not in a.events()[0]

    async def test_private_issue_reaches_only_its_people(self, hub):
        alice, bob = FakeConnection(), FakeConnection()
        await hub.subscribe(hub.register(alice, user_id=ALICE, session_id="a"), "project:ACME")
        await hub.subscribe(hub.register(bob, user_id=BOB, session_id="b"), "project:ACME")
        hub.dispatch(issue_event(private=True, users=(ALICE,)))
        await settle(hub)
        assert len(alice.events()) == 1
        assert bob.events() == []
        assert hub.counters["dropped_audience"] == 1

    async def test_own_visibility(self, hub, authoriser):
        authoriser.visibility[BOB] = "own"
        bob = FakeConnection()
        await hub.subscribe(hub.register(bob, user_id=BOB, session_id="b"), "project:ACME")
        hub.dispatch(issue_event(issue_id=1, users=(ALICE,)))
        hub.dispatch(issue_event(issue_id=2, users=(ALICE, BOB)))
        await settle(hub)
        assert [e["payload"]["issue_id"] for e in bob.events()] == [2]

    async def test_user_topic_reaches_every_connection_of_the_user(self, hub):
        a1, a2, b = FakeConnection(), FakeConnection(), FakeConnection()
        hub.register(a1, user_id=ALICE, session_id="x")
        hub.register(a2, user_id=ALICE, session_id="y")
        hub.register(b, user_id=BOB, session_id="z")
        event = LiveEvent(MessageType.NOTIFICATION_CHANGED, (user_topic(ALICE),), {"reason": "created"})
        hub.dispatch(event.to_channel_message())
        await settle(hub)
        assert a1.types() == a2.types() == ["notification.changed"]
        assert "topic" not in a1.sent[0]
        assert b.sent == []

    async def test_malformed_message_is_ignored(self, hub):
        hub.dispatch({"topics": "nope"})
        assert hub.counters["malformed"] == 1


class TestBackPressure:
    async def test_duplicate_waiting_in_the_queue_is_dropped(self, hub):
        slow = FakeConnection(blocked=True)
        await hub.subscribe(hub.register(slow, user_id=ALICE, session_id="s"), "project:ACME")
        for _ in range(5):
            hub.dispatch(issue_event())
        hub.dispatch(issue_event(issue_id=101))
        slow.gate.set()
        await settle(hub)
        assert [e["payload"]["issue_id"] for e in slow.events()] == [100, 101]
        assert hub.counters["dropped_duplicate"] == 4

    async def test_full_queue_closes_only_that_connection(self, authoriser, clock):
        hub = make_hub(authoriser, clock, send_queue_size=3)
        slow, fast = FakeConnection(blocked=True), FakeConnection()
        await hub.subscribe(hub.register(slow, user_id=ALICE, session_id="s"), "project:ACME")
        await hub.subscribe(hub.register(fast, user_id=BOB, session_id="f"), "project:ACME")
        for issue_id in range(1, 8):
            hub.dispatch(issue_event(issue_id=issue_id, users=(ALICE, BOB)))
            await asyncio.sleep(0)
        await settle(hub)
        assert slow.closed_with == 4408
        assert fast.closed_with is None
        assert [e["payload"]["issue_id"] for e in fast.events()] == list(range(1, 8))
        assert hub.connection_count == 1
        await hub.close()

    async def test_failed_send_drops_the_connection(self, hub):
        class Broken(FakeConnection):
            async def send_json(self, data: Any) -> None:
                raise ConnectionError("gone")

        cid = hub.register(Broken(), user_id=ALICE, session_id="s")
        hub.send(cid, Envelope(MessageType.READY))
        await settle(hub)
        assert hub.connection_count == 0


class TestGrants:
    async def test_stale_grant_is_resolved_again_before_delivery(self, hub, authoriser, clock):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
        clock.now += timedelta(minutes=3)  # under the shortest jittered age (225 s)
        hub.dispatch(issue_event(issue_id=1))
        await settle(hub)
        assert authoriser.reauthorised == 0
        clock.now += timedelta(minutes=3)  # over the setting (300 s)
        hub.dispatch(issue_event(issue_id=2))
        await settle(hub)
        assert authoriser.reauthorised == 1
        assert [e["payload"]["issue_id"] for e in conn.events()] == [1, 2]

    async def test_lost_grant_removes_the_subscription_and_says_so(self, hub, authoriser, clock):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "project:ACME")
        authoriser.revoked.add(ALICE)
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event())
        await settle(hub)
        assert conn.events() == []
        assert conn.sent[-1]["type"] == "unsubscribed"
        assert conn.sent[-1]["payload"] == {"topic": "project:ACME", "reason": "forbidden"}
        assert hub.topics_of(cid) == {}

    async def test_access_changed_rechecks_at_once(self, hub, authoriser):
        alice, bob = FakeConnection(), FakeConnection()
        a = hub.register(alice, user_id=ALICE, session_id="a")
        b = hub.register(bob, user_id=BOB, session_id="b")
        await hub.subscribe(a, "project:ACME")
        await hub.subscribe(b, "project:ACME")
        authoriser.revoked.add(ALICE)
        hub.dispatch(LiveEvent(MessageType.CONTROL_ACCESS_CHANGED, payload={"project_id": ACME}).to_channel_message())
        await settle(hub)
        assert alice.sent[-1]["payload"] == {"topic": "project:ACME", "reason": "forbidden"}
        assert bob.types() == ["subscribed"]
        assert authoriser.reauthorised == 2
        hub.dispatch(issue_event(users=(ALICE, BOB)))
        await settle(hub)
        assert alice.events() == []
        assert len(bob.events()) == 1

    async def test_access_changed_for_another_project_touches_nothing(self, hub, authoriser):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="a"), "project:ACME")
        hub.dispatch(LiveEvent(MessageType.CONTROL_ACCESS_CHANGED, payload={"project_id": SECRET}).to_channel_message())
        await settle(hub)
        assert authoriser.reauthorised == 0


class TestControl:
    async def test_session_revoked_closes_that_session_only(self, hub):
        s1, s1b, s2 = FakeConnection(), FakeConnection(), FakeConnection()
        hub.register(s1, user_id=ALICE, session_id="one")
        hub.register(s1b, user_id=ALICE, session_id="one")
        hub.register(s2, user_id=ALICE, session_id="two")
        hub.dispatch(
            LiveEvent(
                MessageType.CONTROL_SESSION_REVOKED, payload={"user_id": ALICE, "session_id": "one"}
            ).to_channel_message()
        )
        await settle(hub)
        assert (s1.closed_with, s1b.closed_with, s2.closed_with) == (4401, 4401, None)
        assert s1.sent == []  # control messages are never forwarded

    async def test_user_disabled_closes_every_connection_of_the_user(self, hub):
        a1, a2, b = FakeConnection(), FakeConnection(), FakeConnection()
        hub.register(a1, user_id=ALICE, session_id="x")
        hub.register(a2, user_id=ALICE, session_id="y")
        hub.register(b, user_id=BOB, session_id="z")
        hub.dispatch(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": ALICE}).to_channel_message())
        await settle(hub)
        assert (a1.closed_with, a2.closed_with, b.closed_with) == (4401, 4401, None)
        assert hub.connections_of(ALICE) == []

    async def test_resync_all(self, hub):
        a, b = FakeConnection(), FakeConnection()
        hub.register(a, user_id=ALICE, session_id="x")
        hub.register(b, user_id=BOB, session_id="y")
        hub.resync_all()
        await settle(hub)
        assert a.types() == b.types() == ["resync"]

    async def test_resync_all_reads_every_grant_again_before_its_next_delivery(self, hub, authoriser):
        # An access change published while the broker was away never arrives.
        alice, bob = FakeConnection(), FakeConnection()
        await hub.subscribe(hub.register(alice, user_id=ALICE, session_id="a"), "project:ACME")
        await hub.subscribe(hub.register(bob, user_id=BOB, session_id="b"), "project:ACME")
        authoriser.revoked.add(ALICE)
        hub.resync_all()
        await settle(hub)
        assert authoriser.reauthorised == 0  # not all at once: before the next delivery
        assert alice.types() == bob.types() == ["subscribed", "resync"]
        hub.dispatch(issue_event(users=(ALICE, BOB)))
        await settle(hub)
        assert authoriser.reauthorised == 2
        assert alice.types() == ["subscribed", "resync", "unsubscribed"]
        assert alice.sent[-1]["payload"] == {"topic": "project:ACME", "reason": "forbidden"}
        assert bob.types() == ["subscribed", "resync", "issue.updated"]

    async def test_resync_all_with_the_database_down_delivers_nothing(self, hub, authoriser, clock):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="a"), "project:ACME")
        plain = authoriser.reauthorise
        down = True

        async def database(user_id, grant):
            if down:
                raise ConnectionError("database is down")
            return await plain(user_id, grant)

        authoriser.reauthorise = database
        hub.resync_all()
        hub.dispatch(issue_event())
        await settle(hub)
        assert conn.types() == ["subscribed", "resync"]
        down = False
        clock.now += timedelta(seconds=hub.limits.grant_read_timeout_seconds)
        hub.dispatch(issue_event(title="later"))
        await settle(hub)
        assert conn.types() == ["subscribed", "resync", "issue.updated", "resync"]


class TestHeartbeat:
    async def test_ping_then_close_after_two_missed_pongs(self, hub):
        quiet, alive = FakeConnection(), FakeConnection()
        hub.register(quiet, user_id=ALICE, session_id="q")
        a = hub.register(alive, user_id=BOB, session_id="a")
        for _ in range(3):
            hub.heartbeat()
            await settle(hub)
            hub.pong(a)
        assert quiet.types() == ["ping", "ping"]
        assert quiet.closed_with == 4408
        assert alive.types() == ["ping", "ping", "ping"]
        assert alive.closed_with is None

    async def test_counters_are_logged_and_reset(self, hub, caplog):
        hub.register(FakeConnection(), user_id=ALICE, session_id="s")
        with caplog.at_level("INFO", logger="specivo.realtime.hub"):
            hub.log_counters()
        assert "connected=1" in caplog.text
        assert not any(hub.counters.values())


class TestGrantRefresh:
    async def test_refreshes_are_bounded_per_process(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_refresh_concurrency=2)
        gate = asyncio.Event()
        running = 0
        peak = 0
        plain = authoriser.reauthorise

        async def slow_reauthorise(user_id, grant):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await gate.wait()
            running -= 1
            return await plain(user_id, grant)

        authoriser.reauthorise = slow_reauthorise
        conns = [FakeConnection() for _ in range(6)]
        for i, conn in enumerate(conns):
            await hub.subscribe(hub.register(conn, user_id=100 + i, session_id=str(i)), "project:ACME")
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event())
        for _ in range(50):
            await asyncio.sleep(0)
        assert peak == 2
        gate.set()
        await settle(hub)
        assert all(len(c.events()) == 1 for c in conns)
        await hub.close()

    async def test_person_deactivation_supersedes_an_inflight_refresh(self, hub, authoriser, clock):
        conn = FakeConnection()
        authoriser.works_for[BOB] = ALICE
        await hub.subscribe(hub.register(conn, user_id=BOB, session_id="b"), "project:ACME")
        reading = asyncio.Event()
        resume = asyncio.Event()
        original = authoriser.reauthorise

        async def paused_reauthorise(user_id, grant):
            result = await original(user_id, grant)
            reading.set()
            await resume.wait()
            return result

        authoriser.reauthorise = paused_reauthorise
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event())
        await asyncio.wait_for(reading.wait(), timeout=5)
        authoriser.revoked.add(BOB)
        hub.dispatch(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": ALICE}).to_channel_message())
        resume.set()
        await settle(hub)

        assert conn.types() == [MessageType.SUBSCRIBED, MessageType.UNSUBSCRIBED]

    async def test_a_stalled_grant_read_times_out_and_frees_its_slot(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_read_timeout_seconds=0.05, grant_refresh_concurrency=1)
        try:
            conn = FakeConnection()
            await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
            plain = authoriser.reauthorise

            async def stalled(user_id, grant):
                await asyncio.Event().wait()  # a database that never answers

            authoriser.reauthorise = stalled
            clock.now += timedelta(minutes=6)
            hub.dispatch(issue_event())
            await asyncio.sleep(0.2)
            await settle(hub)
            assert conn.events() == []
            assert conn.closed_with is None
            assert hub.counters["grant_refresh_failed"] == 1

            authoriser.reauthorise = plain  # the one slot was released
            clock.now += timedelta(seconds=hub.limits.grant_read_timeout_seconds)
            hub.dispatch(issue_event(title="later"))
            await settle(hub)
            assert conn.types() == ["subscribed", "issue.updated", "resync"]
        finally:
            await hub.close()

    async def test_waiting_for_a_refresh_slot_is_bounded_too(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_read_timeout_seconds=0.05, grant_refresh_concurrency=1)
        try:
            conn = FakeConnection()
            await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="a"), "project:ACME")
            clock.now += timedelta(minutes=6)
            async with hub._refresh_slots:  # every slot taken: no read can start
                hub.dispatch(issue_event())
                await asyncio.sleep(0.2)
            await settle(hub)
            assert authoriser.reauthorised == 0
            assert conn.events() == []
            assert hub.counters["grant_refresh_failed"] == 1
        finally:
            await hub.close()

    async def test_a_stalled_subscribe_read_closes_1013_and_one_users_stall_stays_theirs(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_read_timeout_seconds=0.05)
        try:
            reads: list[int] = []

            async def stalled(user_id, ref):
                reads.append(user_id)
                await asyncio.Event().wait()  # a database that never answers

            plain = authoriser.authorise
            authoriser.authorise = stalled
            first = FakeConnection()
            with pytest.raises(UnknownConnection):
                await hub.subscribe(hub.register(first, user_id=ALICE, session_id="a"), "project:ACME")
            await settle(hub)
            assert first.closed_with == 1013
            assert first.types() == []  # no subscribed reply: the client reconnects with backoff

            # The same user again: closed at once, without a read.
            again = FakeConnection()
            with pytest.raises(UnknownConnection):
                await hub.subscribe(hub.register(again, user_id=ALICE, session_id="b"), "project:ACME")
            await settle(hub)
            assert again.closed_with == 1013
            assert reads == [ALICE]
            assert hub.counters["subscribe_stalled"] == 1

            # Another user still reads: one user's slow read does not close the others.
            authoriser.authorise = plain
            bob = FakeConnection()
            assert (await hub.subscribe(hub.register(bob, user_id=BOB, session_id="c"), "project:ACME")).ok
            assert hub.counters["subscribe_timed_out"] == 1
        finally:
            await hub.close()

    async def test_stalls_of_two_users_fail_every_subscribe_fast(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_read_timeout_seconds=0.05)
        try:
            reads: list[int] = []

            async def stalled(user_id, ref):
                reads.append(user_id)
                await asyncio.Event().wait()

            authoriser.authorise = stalled
            for user_id in (ALICE, BOB):
                with pytest.raises(UnknownConnection):
                    await hub.subscribe(hub.register(FakeConnection(), user_id=user_id, session_id="s"), "project:ACME")
            carol = FakeConnection()
            with pytest.raises(UnknownConnection):
                await hub.subscribe(hub.register(carol, user_id=3, session_id="s"), "project:ACME")
            await settle(hub)
            assert carol.closed_with == 1013
            assert reads == [ALICE, BOB]  # Carol's subscribe did not read
        finally:
            await hub.close()

    async def test_subscribe_reads_are_capped_by_their_own_slots(self, authoriser, clock):
        hub = make_hub(authoriser, clock, grant_read_timeout_seconds=5.0, grant_refresh_concurrency=2)
        try:
            in_flight = peak = 0
            release = asyncio.Event()
            plain = authoriser.authorise

            async def slow(user_id, ref):
                nonlocal in_flight, peak
                in_flight += 1
                peak = max(peak, in_flight)
                await release.wait()
                in_flight -= 1
                return await plain(user_id, ref)

            authoriser.authorise = slow
            subscribes = [
                asyncio.create_task(
                    hub.subscribe(hub.register(FakeConnection(), user_id=10 + i, session_id="s"), "project:ACME")
                )
                for i in range(5)
            ]
            await asyncio.sleep(0.05)
            assert peak == 2
            release.set()
            results = await asyncio.gather(*subscribes)
            assert all(r.ok for r in results)
        finally:
            await hub.close()

    async def test_grant_ages_are_jittered(self, hub):
        ttls = set()
        for i in range(10):
            cid = hub.register(FakeConnection(), user_id=100 + i, session_id=str(i))
            await hub.subscribe(cid, "project:ACME")
            ttls.add(hub._get(cid).subs[project_topic(ACME)].ttl)
        assert len(ttls) > 1
        assert all(225 <= t <= 300 for t in ttls)

    @pytest.mark.parametrize("error", [ConnectionError("database is down"), RuntimeError("unexpected")])
    async def test_failed_refresh_delivers_nothing_then_retries_and_resyncs(self, hub, authoriser, clock, error):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
        plain = authoriser.reauthorise
        calls = 0

        async def flaky(user_id, grant):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise error
            return await plain(user_id, grant)

        authoriser.reauthorise = flaky
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event(issue_id=1))
        await settle(hub)
        # Fail closed: the connection stays open, but the event is not sent on
        # a grant that could not be confirmed.
        assert conn.closed_with is None
        assert hub.connection_count == 1
        assert conn.events() == []
        assert hub.counters["grant_refresh_failed"] == 1

        for issue_id in range(2, 12):
            hub.dispatch(issue_event(issue_id=issue_id))
        hub.heartbeat()
        await settle(hub)
        assert calls == 1
        assert conn.events() == []
        assert conn.types() == [MessageType.SUBSCRIBED, MessageType.PING]

        clock.now += timedelta(seconds=hub.limits.grant_read_timeout_seconds)
        hub.dispatch(issue_event(issue_id=12))
        hub.dispatch(issue_event(issue_id=13))
        await settle(hub)
        assert calls == 2
        assert [e["payload"]["issue_id"] for e in conn.events()] == [12, 13]
        assert conn.types().count(MessageType.RESYNC) == 1

    async def test_heartbeat_recovers_a_quiet_subscription_after_a_failed_refresh(self, hub, authoriser, clock):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
        plain = authoriser.reauthorise

        async def down(user_id, grant):
            raise ConnectionError("database is down")

        authoriser.reauthorise = down
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event(issue_id=1))
        await settle(hub)
        authoriser.reauthorise = plain

        # No event follows the lost one: only the heartbeat can tell the client to refetch.
        clock.now += timedelta(seconds=hub.limits.grant_read_timeout_seconds)
        hub.heartbeat()
        await settle(hub)
        assert conn.events() == []
        assert conn.types() == [MessageType.SUBSCRIBED, MessageType.PING, MessageType.RESYNC]


class TestAudienceGuard:
    async def test_issue_event_without_audience_is_dropped(self, hub, caplog):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
        bare = LiveEvent(MessageType.ISSUE_UPDATED, (project_topic(ACME),), {"issue_id": 1})
        with caplog.at_level("ERROR", logger="specivo.realtime.hub"):
            hub.dispatch(bare.to_channel_message())
        await settle(hub)
        assert conn.events() == []
        assert hub.counters["dropped_no_audience"] == 1
        assert "without an audience" in caplog.text

    async def test_project_changed_needs_none(self, hub):
        conn = FakeConnection()
        await hub.subscribe(hub.register(conn, user_id=ALICE, session_id="s"), "project:ACME")
        changed = LiveEvent(MessageType.PROJECT_CHANGED, (project_topic(ACME),), {"project_id": ACME, "count": 25})
        hub.dispatch(changed.to_channel_message())
        await settle(hub)
        assert [e["type"] for e in conn.events()] == ["project.changed"]


async def test_publisher_failures_are_in_the_counter_log(hub, caplog):
    from specivo.realtime.publisher import stats

    stats["publish_failed"] += 3
    with caplog.at_level("INFO", logger="specivo.realtime.hub"):
        hub.log_counters()
    assert "publish_failed=3" in caplog.text
    assert stats["publish_failed"] == 0


def access_changed(**payload: int) -> dict[str, Any]:
    return LiveEvent(MessageType.CONTROL_ACCESS_CHANGED, payload=payload).to_channel_message()


def pause_authorise(authoriser: FakeAuthoriser, reads: int = 1) -> tuple[asyncio.Event, asyncio.Event]:
    """Make the next *reads* ``authorise`` calls each read their grant, then wait: (read, resume).

    ``read`` is set after each read; set ``resume`` to let that read return (it is cleared again).
    """
    read, resume = asyncio.Event(), asyncio.Event()
    original = authoriser.authorise
    left = reads
    authoriser.authorise_calls = 0  # type: ignore[attr-defined]

    async def paused(user_id, ref):
        nonlocal left
        authoriser.authorise_calls += 1  # type: ignore[attr-defined]
        result = await original(user_id, ref)
        if left > 0:
            left -= 1
            read.set()
            await resume.wait()
            resume.clear()
        return result

    authoriser.authorise = paused
    return read, resume


async def cross_with_access_change(hub, authoriser, read, resume, user_id: int, change: str | None) -> None:
    """Wait for a read, change the access (when *change* is given), send access_changed, let the read return."""
    await asyncio.wait_for(read.wait(), timeout=5)
    read.clear()
    if change is not None:
        change_access(authoriser, user_id, change)
    hub.dispatch(access_changed(user_id=user_id))
    resume.set()


#: How the access changes while the grant is read: lost, or narrowed to the user's own issues.
CHANGES = ["revoked", "narrowed"]


def change_access(authoriser: FakeAuthoriser, user_id: int, change: str) -> None:
    if change == "revoked":
        authoriser.revoked.add(user_id)
    else:
        authoriser.visibility[user_id] = "own"


class TestAccessChangeDuringSubscribe:
    """A grant read before an access change must never be used for a delivery."""

    @pytest.mark.parametrize("change", CHANGES)
    async def test_new_subscription(self, hub, authoriser, change):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        read, resume = pause_authorise(authoriser)
        subscribing = asyncio.create_task(hub.subscribe(cid, "project:ACME"))
        await cross_with_access_change(hub, authoriser, read, resume, ALICE, change)
        result = await subscribing
        # Someone else's public issue: the grant read before the change shows it, the current one does not.
        hub.dispatch(issue_event(users=(BOB,)))
        await settle(hub)

        assert conn.events() == []
        # The grant was read again at once, before the subscription existed.
        assert authoriser.authorise_calls == 2
        if change == "revoked":
            assert not result.ok
            assert [(m["type"], m["payload"]) for m in conn.sent] == [
                ("subscribed", {"topic": "project:ACME", "reason": "not_found"})
            ]
            assert hub.topics_of(cid) == {}
        else:
            assert result.ok
            assert hub._get(cid).subs[project_topic(ACME)].grant.visibility == "own"
            assert authoriser.reauthorised == 0

    @pytest.mark.parametrize("change", CHANGES)
    async def test_existing_subscription_under_another_key(self, authoriser, clock, change):
        hub = make_hub(authoriser, clock)
        # The writer waits on the socket, so the refresh queued by the access change runs after the subscribe.
        conn = FakeConnection(blocked=True)
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        assert (await hub.subscribe(cid, "issue:ACME-1")).ok
        read, resume = pause_authorise(authoriser)
        subscribing = asyncio.create_task(hub.subscribe(cid, "issue:OLD-1"))
        await cross_with_access_change(hub, authoriser, read, resume, ALICE, change)
        result = await subscribing
        hub.dispatch(issue_event(users=(BOB,)))
        conn.gate.set()
        await settle(hub)

        assert conn.events() == []
        replies = [(m["type"], m["payload"]["topic"], m["payload"].get("reason")) for m in conn.sent]
        if change == "revoked":
            # The second key is refused; the first is reported lost. No key is left "subscribed".
            assert not result.ok
            assert replies == [
                ("subscribed", "issue:ACME-1", None),
                ("unsubscribed", "issue:ACME-1", "forbidden"),
                ("subscribed", "issue:OLD-1", "not_found"),
            ]
            assert hub.topics_of(cid) == {}
        else:
            assert result.ok
            assert replies == [("subscribed", "issue:ACME-1", None), ("subscribed", "issue:OLD-1", None)]
            assert hub._get(cid).subs[issue_topic(100)].grant.visibility == "own"
        await hub.close()

    async def test_access_changing_across_every_read_stores_the_grant_expired(self, hub, authoriser):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        read, resume = pause_authorise(authoriser, reads=3)
        subscribing = asyncio.create_task(hub.subscribe(cid, "project:ACME"))
        for _ in range(2):
            await cross_with_access_change(hub, authoriser, read, resume, ALICE, None)
        await cross_with_access_change(hub, authoriser, read, resume, ALICE, "narrowed")
        assert (await subscribing).ok
        hub.dispatch(issue_event(users=(BOB,)))
        await settle(hub)

        assert authoriser.authorise_calls == 3
        # Stored expired: the writer read it again before the event, with the change applied.
        assert authoriser.reauthorised == 1
        assert conn.events() == []
        assert conn.types() == [MessageType.SUBSCRIBED]

    async def test_resubscribe_while_an_older_refresh_is_queued(self, authoriser, clock):
        """A refresh queued for the old subscription must not report the new one lost."""
        hub = make_hub(authoriser, clock)
        conn = FakeConnection(blocked=True)
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "project:ACME")
        hub.dispatch(access_changed(user_id=ALICE))  # queues a refresh behind the blocked reply
        hub.unsubscribe(cid, "project:ACME")
        read, resume = pause_authorise(authoriser)
        subscribing = asyncio.create_task(hub.subscribe(cid, "project:ACME"))
        await cross_with_access_change(hub, authoriser, read, resume, ALICE, "narrowed")
        assert (await subscribing).ok
        hub.dispatch(issue_event(users=(ALICE,)))
        conn.gate.set()
        await settle(hub)

        assert conn.types() == [
            MessageType.SUBSCRIBED,
            MessageType.UNSUBSCRIBED,
            MessageType.SUBSCRIBED,
            MessageType.ISSUE_UPDATED,
        ]
        assert hub._get(cid).subs[project_topic(ACME)].grant.visibility == "own"
        await hub.close()

    async def test_unrelated_subscribe_keeps_its_fresh_grant(self, hub, authoriser):
        """Without an access change during the read the grant is used as read: no extra read."""
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "project:ACME")
        hub.dispatch(issue_event())
        await settle(hub)
        assert len(conn.events()) == 1
        assert authoriser.reauthorised == 0

    async def test_a_lost_grant_is_reported_under_every_key(self, hub, authoriser):
        conn = FakeConnection()
        cid = hub.register(conn, user_id=ALICE, session_id="s")
        await hub.subscribe(cid, "issue:ACME-1")
        await hub.subscribe(cid, "issue:OLD-1")
        authoriser.revoked.add(ALICE)
        hub.dispatch(access_changed(user_id=ALICE))
        await settle(hub)

        lost = [m["payload"]["topic"] for m in conn.sent if m["type"] == "unsubscribed"]
        assert sorted(lost) == ["issue:ACME-1", "issue:OLD-1"]


class TestAgentGrantsFollowAccessChanges:
    async def test_inflight_refresh_superseded_by_the_agents_own_access_change(self, hub, authoriser, clock):
        """The refresh read before the change must not be applied: the identity check on the grant pins it."""
        conn = FakeConnection()
        authoriser.works_for[BOB] = ALICE
        await hub.subscribe(hub.register(conn, user_id=BOB, session_id="b"), "project:ACME")
        reading, resume = asyncio.Event(), asyncio.Event()
        original = authoriser.reauthorise

        async def paused_reauthorise(user_id, grant):
            result = await original(user_id, grant)
            reading.set()
            await resume.wait()
            authoriser.reauthorise = original
            return result

        authoriser.reauthorise = paused_reauthorise
        clock.now += timedelta(minutes=6)
        hub.dispatch(issue_event())
        await asyncio.wait_for(reading.wait(), timeout=5)
        authoriser.revoked.add(BOB)
        hub.dispatch(access_changed(user_id=BOB))
        resume.set()
        await settle(hub)

        assert conn.events() == []
        assert conn.types() == [MessageType.SUBSCRIBED, MessageType.UNSUBSCRIBED]

    async def test_person_demoted_while_the_agent_holds_an_admin_grant(self, hub, authoriser):
        conn = FakeConnection()
        authoriser.works_for[BOB] = ALICE
        authoriser.admins.add(BOB)
        cid = hub.register(conn, user_id=BOB, session_id="b")
        await hub.subscribe(cid, "project:ACME")
        assert hub._get(cid).subs[project_topic(ACME)].grant.is_admin
        # Single sign-on takes the administrator flag from the person: the agent keeps only its own roles.
        authoriser.admins.discard(BOB)
        authoriser.visibility[BOB] = "own"
        hub.dispatch(access_changed(user_id=ALICE))
        hub.dispatch(issue_event(private=True, users=(ALICE,)))
        await settle(hub)

        grant = hub._get(cid).subs[project_topic(ACME)].grant
        assert not grant.is_admin and grant.visibility == "own"
        assert conn.events() == []

    async def test_group_membership_removal_of_the_person(self, hub, authoriser):
        conn = FakeConnection()
        authoriser.works_for[BOB] = ALICE
        await hub.subscribe(hub.register(conn, user_id=BOB, session_id="b"), "project:ACME")
        # The person's group gave the project: without it the agent's grant is lost.
        authoriser.revoked.add(BOB)
        hub.dispatch(access_changed(user_id=ALICE))
        await settle(hub)
        assert conn.types() == [MessageType.SUBSCRIBED, MessageType.UNSUBSCRIBED]


class TestWorksForIndex:
    async def test_a_persons_access_change_reaches_only_their_agents(self, hub, authoriser):
        carol, dave = 3, 4
        authoriser.works_for.update({BOB: ALICE, dave: carol})
        agent, other, person = FakeConnection(), FakeConnection(), FakeConnection()
        agent_id = hub.register(agent, user_id=BOB, session_id="b")
        other_id = hub.register(other, user_id=dave, session_id="d")
        hub.register(person, user_id=carol, session_id="c")
        for cid in (agent_id, other_id):
            await hub.subscribe(cid, "project:ACME")

        assert hub._by_works_for == {ALICE: {agent_id}, carol: {other_id}}
        assert hub.expire_grants(user_id=ALICE) == 1
        assert hub.expire_grants(user_id=carol) == 1

    async def test_the_index_follows_a_new_person_and_is_cleaned_up(self, hub, authoriser, clock):
        carol = 3
        authoriser.works_for[BOB] = ALICE
        conn = FakeConnection()
        cid = hub.register(conn, user_id=BOB, session_id="b")
        await hub.subscribe(cid, "project:ACME")
        await hub.subscribe(cid, "issue:ACME-1")
        assert hub._by_works_for == {ALICE: {cid}}

        # The agent now works for someone else: its refreshed grants move it in the index.
        authoriser.works_for[BOB] = carol
        hub.expire_grants(user_id=BOB)
        await settle(hub)
        assert hub._by_works_for == {carol: {cid}}

        hub.unsubscribe(cid, "project:ACME")
        assert hub._by_works_for == {carol: {cid}}
        hub.unsubscribe(cid, "issue:ACME-1")
        assert hub._by_works_for == {}

        await hub.subscribe(cid, "project:ACME")
        await hub.unregister(cid)
        assert hub._by_works_for == {}

    async def test_a_dropped_connection_leaves_the_index(self, hub, authoriser):
        authoriser.works_for[BOB] = ALICE
        cid = hub.register(FakeConnection(), user_id=BOB, session_id="b")
        await hub.subscribe(cid, "project:ACME")
        hub.dispatch(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": BOB}).to_channel_message())
        await settle(hub)
        assert hub._by_works_for == {}


class TestRefreshAcrossAccessChange:
    async def test_a_refresh_moving_to_another_person_is_read_again(self, hub, authoriser):
        """The new person's access change during the read cannot find the subscription: read again."""
        carol = 3
        conn = FakeConnection()
        authoriser.works_for[BOB] = ALICE
        cid = hub.register(conn, user_id=BOB, session_id="b")
        await hub.subscribe(cid, "project:ACME")
        authoriser.works_for[BOB] = carol
        reading, resume = asyncio.Event(), asyncio.Event()
        original = authoriser.reauthorise

        async def paused_reauthorise(user_id, grant):
            result = await original(user_id, grant)
            authoriser.reauthorise = original
            reading.set()
            await resume.wait()
            return result

        authoriser.reauthorise = paused_reauthorise
        hub.dispatch(access_changed(user_id=BOB))  # the agent now works for Carol
        await asyncio.wait_for(reading.wait(), timeout=5)
        authoriser.visibility[BOB] = "own"  # Carol lost access to other people's issues
        hub.dispatch(access_changed(user_id=carol))
        resume.set()
        hub.dispatch(issue_event(users=(ALICE,)))
        await settle(hub)

        grant = hub._get(cid).subs[project_topic(ACME)].grant
        assert (grant.works_for_id, grant.visibility) == (carol, "own")
        assert conn.events() == []


class TestWorksForIndexMatchesAFullScan:
    @pytest.mark.parametrize("changed", [1, 2, 3, 4, 5])
    async def test_expire_reaches_what_a_scan_of_every_grant_would(self, hub, authoriser, changed):
        # 1 and 3 are people; 2 works for 1, 4 for 3, 5 for 1.
        authoriser.works_for.update({2: 1, 4: 3, 5: 1})
        for user_id in (1, 2, 3, 4, 5):
            cid = hub.register(FakeConnection(), user_id=user_id, session_id=str(user_id))
            await hub.subscribe(cid, "project:ACME")
            await hub.subscribe(cid, "issue:ACME-1")
        expected = sum(
            1
            for conn in hub._conns.values()
            for sub in conn.subs.values()
            if changed in (conn.user_id, sub.grant.works_for_id)
        )
        assert hub.expire_grants(user_id=changed) == expected
