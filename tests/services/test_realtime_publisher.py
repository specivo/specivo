"""Live events leave only after the transaction commits, never fail the write, and collapse in bursts."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.realtime import publisher as publisher_module
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import Audience, LiveEvent, issue_topic, project_topic, user_topic
from specivo.realtime.publisher import (
    BURST_LIMIT,
    RedisPublisher,
    collapse_bursts,
    drain,
    publish,
    publish_now,
    set_publisher,
)
from specivo.services.webhook_events import suppress_webhook_events
from specivo.tasks._async import run_async, task_session

pytestmark = pytest.mark.service


def _event(issue_id: int = 1, project_id: int = 1, *, topics: tuple[str, ...] | None = None) -> LiveEvent:
    return LiveEvent(
        MessageType.ISSUE_UPDATED,
        topics if topics is not None else (project_topic(project_id), issue_topic(issue_id)),
        {"issue_id": issue_id},
        Audience(project_id=project_id),
    )


@pytest.fixture
async def real_session(db_engine):
    """A session that really commits (it writes nothing): the rollback fixture's own savepoints get in the way."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        yield session


@pytest.mark.asyncio(loop_scope="function")
class TestCommitAndRollback:
    async def test_published_once_after_commit_never_before(self, db_session: AsyncSession, realtime_recorder):
        event = _event()
        publish(db_session, event)
        await db_session.flush()
        assert realtime_recorder.pending == []
        assert realtime_recorder.flush() == []

        await db_session.commit()
        assert realtime_recorder.flush() == [event]
        await db_session.commit()
        assert realtime_recorder.flush() == []
        assert realtime_recorder.published == [event]

    async def test_rollback_publishes_nothing(self, db_session: AsyncSession, realtime_recorder):
        await db_session.execute(text("SELECT 1"))
        publish(db_session, _event())
        await db_session.rollback()
        await db_session.commit()
        assert realtime_recorder.flush() == []

    async def test_rolled_back_savepoint_drops_only_its_own_events(self, real_session: AsyncSession, realtime_recorder):
        before = _event(1)
        inside = _event(2)
        await real_session.execute(text("SELECT 1"))
        publish(real_session, before)
        with pytest.raises(RuntimeError):
            async with real_session.begin_nested():
                publish(real_session, inside)
                raise RuntimeError("the nested write failed")
        await real_session.commit()
        assert realtime_recorder.flush() == [before]

    async def test_nested_savepoints(self, real_session: AsyncSession, realtime_recorder):
        outer_kept, inner_dropped, after = _event(1), _event(2), _event(3)
        await real_session.execute(text("SELECT 1"))
        async with real_session.begin_nested():
            publish(real_session, outer_kept)
            with pytest.raises(RuntimeError):
                async with real_session.begin_nested():
                    publish(real_session, inner_dropped)
                    raise RuntimeError("inner failure")
        publish(real_session, after)
        await real_session.commit()
        assert realtime_recorder.flush() == [outer_kept, after]

    async def test_released_savepoint_keeps_its_events(self, real_session: AsyncSession, realtime_recorder):
        event = _event()
        await real_session.execute(text("SELECT 1"))
        async with real_session.begin_nested():
            publish(real_session, event)
        # SQLAlchemy fires after_commit on the release too; nothing may leave before the real commit.
        assert realtime_recorder.pending == []
        await real_session.commit()
        assert realtime_recorder.flush() == [event]

    async def test_outer_rollback_after_savepoint_drops_everything(self, real_session: AsyncSession, realtime_recorder):
        await real_session.execute(text("SELECT 1"))
        async with real_session.begin_nested():
            publish(real_session, _event())
        await real_session.rollback()
        await real_session.commit()
        assert realtime_recorder.flush() == []

    async def test_suppressed_session_queues_nothing(self, db_session: AsyncSession, realtime_recorder):
        suppress_webhook_events(db_session)
        publish(db_session, _event())
        await db_session.commit()
        assert realtime_recorder.flush() == []

    async def test_issue_event_without_audience_is_refused(self, db_session: AsyncSession, realtime_recorder):
        bare = LiveEvent(MessageType.ISSUE_UPDATED, (project_topic(1), issue_topic(2)), {"issue_id": 2})
        with pytest.raises(ValueError, match="needs an audience"):
            publish(db_session, bare)
        await publish_now(bare)  # never raises, but drops it
        publish(db_session, LiveEvent(MessageType.PROJECT_CHANGED, (project_topic(1),), {"project_id": 1}))
        publish(db_session, LiveEvent(MessageType.NOTIFICATION_CHANGED, (user_topic(1),), {"reason": "read"}))
        await db_session.commit()
        assert realtime_recorder.types() == []
        assert [e.type for e in realtime_recorder.flush()] == ["project.changed", "notification.changed"]

    async def test_publish_now_skips_the_transaction(self, realtime_recorder):
        control = LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": 4})
        await publish_now(control)
        assert realtime_recorder.published == [control]


@pytest.mark.asyncio(loop_scope="function")
class TestBursts:
    async def test_up_to_the_limit_nothing_collapses(self, db_session: AsyncSession, realtime_recorder):
        events = [_event(i) for i in range(BURST_LIMIT)]
        for event in events:
            publish(db_session, event)
        await db_session.commit()
        assert realtime_recorder.flush() == events

    async def test_over_the_limit_one_project_changed(self, db_session: AsyncSession, realtime_recorder):
        for i in range(BURST_LIMIT + 1):
            publish(db_session, _event(i, project_id=1))
        publish(db_session, _event(500, project_id=2))
        publish(
            db_session,
            LiveEvent(MessageType.ISSUE_CREATED, (project_topic(1),), {"issue_id": 900}, Audience(project_id=1)),
        )
        publish(db_session, LiveEvent(MessageType.NOTIFICATION_CHANGED, (user_topic(3),), {"reason": "created"}))
        await db_session.commit()
        sent = realtime_recorder.flush()

        changed = [e for e in sent if e.type == MessageType.PROJECT_CHANGED]
        assert len(changed) == 1
        assert changed[0].topics == ("project:1",)
        assert changed[0].payload == {"project_id": 1, "count": BURST_LIMIT + 2}
        assert changed[0].audience is None
        # Issue events keep their issue topic; the created event had only the project topic.
        updates = [e for e in sent if e.type == MessageType.ISSUE_UPDATED and e.audience.project_id == 1]
        assert len(updates) == BURST_LIMIT + 1
        assert all(e.topics == (issue_topic(e.payload["issue_id"]),) for e in updates)
        assert not any(e.type == MessageType.ISSUE_CREATED for e in sent)
        # Other projects and the user topic are untouched.
        assert any(e.topics == (project_topic(2), issue_topic(500)) for e in sent)
        assert any(e.type == MessageType.NOTIFICATION_CHANGED for e in sent)


def test_collapse_keeps_event_ids():
    events = [_event(i) for i in range(BURST_LIMIT + 1)]
    collapsed = collapse_bursts(events)
    assert [e.id for e in collapsed[:-1]] == [e.id for e in events]


@pytest.fixture
def failing_redis(monkeypatch):
    """A RedisPublisher whose Redis is unreachable."""

    async def unreachable():
        raise ConnectionError("Redis is down")

    monkeypatch.setattr(publisher_module, "get_redis", unreachable)
    redis_publisher = RedisPublisher()
    previous = set_publisher(redis_publisher)
    yield redis_publisher
    set_publisher(previous)


@pytest.mark.asyncio(loop_scope="function")
class TestRedisOutage:
    async def test_commit_succeeds_and_a_warning_is_logged(self, db_session: AsyncSession, failing_redis, caplog):
        publish(db_session, _event())
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            await db_session.commit()
            await drain()
        assert "Lost 1 live event(s)" in caplog.text
        assert any(r.levelno == logging.ERROR for r in caplog.records)
        assert publisher_module.stats["publish_failed"] >= 1

    async def test_publish_now_does_not_raise(self, failing_redis, caplog, monkeypatch):
        monkeypatch.setattr(publisher_module, "CONTROL_RETRY_DELAYS", (0.0,))
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            await publish_now(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": 1}))
            await failing_redis.drain()
        assert "trying again" in caplog.text
        assert "Lost 1 control message(s)" in caplog.text


class FlakyRedis:
    """Refuses the first *failures* sends (a publish or a pipeline), then records what is published."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.published: list[str] = []

    def _attempt(self) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("Redis is busy")

    async def publish(self, channel: str, message: str) -> None:
        self._attempt()
        self.published.append(message)

    def pipeline(self, transaction: bool = False) -> FlakyPipeline:
        return FlakyPipeline(self)


class FlakyPipeline:
    def __init__(self, redis: FlakyRedis) -> None:
        self.redis = redis
        self.queued: list[str] = []

    async def __aenter__(self) -> FlakyPipeline:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def publish(self, channel: str, message: str) -> None:
        self.queued.append(message)

    async def execute(self) -> None:
        self.redis._attempt()
        self.redis.published.extend(self.queued)


@pytest.fixture
def flaky(monkeypatch):
    """Install a RedisPublisher on a FlakyRedis; no wait between the retries of control messages."""

    def install(failures: int) -> tuple[RedisPublisher, FlakyRedis]:
        redis = FlakyRedis(failures)

        async def get_redis():
            return redis

        monkeypatch.setattr(publisher_module, "get_redis", get_redis)
        monkeypatch.setattr(publisher_module, "CONTROL_RETRY_DELAYS", (0.0, 0.0, 0.0))
        monkeypatch.setattr(publisher_module, "stats", Counter())
        return RedisPublisher(), redis

    return install


def _published_types(redis: FlakyRedis) -> list[str]:
    return [json.loads(m)["type"] for m in redis.published]


@pytest.mark.asyncio(loop_scope="function")
class TestControlRetry:
    async def test_a_failed_control_message_is_sent_again(self, flaky, caplog):
        publisher, redis = flaky(2)
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            await publisher.send_now(LiveEvent(MessageType.CONTROL_SESSION_REVOKED, payload={"session_id": "s"}))
            await publisher.drain()
        assert _published_types(redis) == [MessageType.CONTROL_SESSION_REVOKED]
        assert caplog.text.count("trying again") == 2
        assert "Lost" not in caplog.text

    async def test_a_control_message_is_lost_once_the_tries_run_out(self, flaky, caplog):
        publisher, redis = flaky(10)
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            publisher.dispatch([LiveEvent(MessageType.CONTROL_ACCESS_CHANGED, payload={"project_id": 1})])
            await publisher.drain()
        assert redis.published == []
        assert redis.failures == 6  # the first send and three more
        assert publisher_module.stats["publish_failed"] == 1
        assert "Lost 1 control message(s)" in caplog.text

    async def test_only_the_control_messages_of_a_failed_batch_are_sent_again(self, flaky):
        publisher, redis = flaky(1)
        publisher.dispatch([_event(), LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": 1})])
        await publisher.drain()
        assert _published_types(redis) == [MessageType.CONTROL_USER_DISABLED]
        assert publisher_module.stats["publish_failed"] == 1  # the data event: clients recover on resync

    async def test_the_retry_delays_are_used_in_order_with_jitter(self, flaky, monkeypatch):
        publisher, _redis = flaky(10)
        monkeypatch.setattr(publisher_module, "CONTROL_RETRY_DELAYS", (0.5, 2.0, 8.0, 30.0))
        waits: list[float] = []
        real_sleep = asyncio.sleep

        async def sleep(seconds: float) -> None:
            waits.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(publisher_module.asyncio, "sleep", sleep)
        await publisher.send_now(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": 1}))
        await publisher.drain()
        assert len(waits) == 4
        for wait, base in zip(waits, (0.5, 2.0, 8.0, 30.0), strict=True):
            assert 0.75 * base <= wait <= 1.25 * base

    async def test_drain_cancels_a_retry_past_its_deadline_and_counts_it_lost(self, flaky, monkeypatch, caplog):
        publisher, redis = flaky(1)
        monkeypatch.setattr(publisher_module, "CONTROL_RETRY_DELAYS", (60.0,))
        monkeypatch.setattr(publisher_module, "DRAIN_TIMEOUT_SECONDS", 0.05)
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            await publisher.send_now(LiveEvent(MessageType.CONTROL_SESSION_REVOKED, payload={"session_id": "s"}))
            await publisher.drain()
        assert redis.published == []
        assert not [t for t in publisher._tasks if not t.done()]
        assert publisher_module.stats["publish_failed"] == 1
        assert "cancelled" in caplog.text
        assert "Lost 1 control message(s)" in caplog.text


class SlowRecorder(RedisPublisher):
    """Sends nothing, but only after a delay, like a slow Redis."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[LiveEvent] = []

    async def _send(self, events: list[LiveEvent]) -> None:
        await asyncio.sleep(0.05)
        self.sent.extend(events)


@pytest.fixture
def slow_recorder():
    recorder = SlowRecorder()
    previous = set_publisher(recorder)
    yield recorder
    set_publisher(previous)


async def _commit_in_task_session(event: LiveEvent) -> None:
    async with task_session() as session:
        await session.execute(text("SELECT 1"))
        publish(session, event)
        await session.commit()


class TestTaskSession:
    """A Celery task's loop closes right after its coroutine: the sends must be awaited first."""

    def test_sends_finish_before_the_task_loop_closes(self, slow_recorder):
        event = _event()
        run_async(_commit_in_task_session(event))
        assert slow_recorder.sent == [event]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_drain_waits_for_sends_in_flight(self, slow_recorder):
        event = _event()
        await _commit_in_task_session(event)
        assert slow_recorder.sent == [event]
        await drain()  # nothing left: returns at once


def test_tasks_of_closed_loops_are_dropped():
    """A Celery loop that closes with a send still pending must not leave the task behind forever."""
    hanging = RedisPublisher()

    async def never(events):
        await asyncio.Event().wait()

    hanging._send = never  # type: ignore[method-assign]

    async def commit_without_drain():
        hanging.dispatch([_event()])

    loop = asyncio.new_event_loop()
    loop.run_until_complete(commit_without_drain())
    loop.close()
    assert len(hanging._tasks) == 1

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(commit_without_drain())
        assert len(hanging._tasks) == 1
        assert all(not t.get_loop().is_closed() for t in hanging._tasks)
        for task in hanging._tasks:
            task.cancel()
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()
