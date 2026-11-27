"""Live events leave only after the transaction commits, never fail the write, and collapse in bursts."""

from __future__ import annotations

import asyncio
import logging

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

    async def test_savepoint_rollback_keeps_the_queue_until_the_outer_commit(
        self, db_session: AsyncSession, realtime_recorder
    ):
        """Like the webhook outbox ids: only the outermost rollback clears the queue."""
        event = _event()
        savepoint = await db_session.begin_nested()
        publish(db_session, event)
        await savepoint.rollback()
        assert realtime_recorder.pending == []
        await db_session.commit()
        assert realtime_recorder.flush() == [event]

    async def test_suppressed_session_queues_nothing(self, db_session: AsyncSession, realtime_recorder):
        suppress_webhook_events(db_session)
        publish(db_session, _event())
        await db_session.commit()
        assert realtime_recorder.flush() == []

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
        publish(db_session, LiveEvent(MessageType.ISSUE_CREATED, (project_topic(1),), {"issue_id": 900}))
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
        assert "Could not publish 1 live event(s)" in caplog.text

    async def test_publish_now_does_not_raise(self, failing_redis, caplog):
        with caplog.at_level(logging.WARNING, logger="specivo.realtime.publisher"):
            await publish_now(LiveEvent(MessageType.CONTROL_USER_DISABLED, payload={"user_id": 1}))
        assert "Could not publish" in caplog.text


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
