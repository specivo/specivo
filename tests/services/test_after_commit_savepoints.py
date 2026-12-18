"""Work queued for after commit waits for the outermost commit, not for a released savepoint.

SQLAlchemy fires ``after_commit`` when a ``begin_nested()`` block is released
as well as when the outermost transaction commits. These tests use a session
that really commits (it writes nothing): the rollback fixture's own savepoints
get in the way.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from specivo.core.after_commit import AfterCommitQueue
from specivo.services import attachment_service, entity_link_index, search_index_service, webhook_events
from specivo.services.attachment_service import unlink_after_commit

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_APPLY_ASYNC = "specivo.tasks.webhooks.deliver_webhook.apply_async"


@pytest.fixture
async def real_session(db_engine):
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        await session.execute(text("SELECT 1"))
        yield session


def _queue_deliveries(session: AsyncSession, *delivery_ids: int) -> None:
    """Queue deliveries the way ``emit`` does after writing their outbox rows."""
    session.info.setdefault(webhook_events._PENDING_KEY, []).extend(delivery_ids)


def _queued(apply_async) -> list[int]:
    return [call.kwargs["args"][0] for call in apply_async.call_args_list]


class TestWebhookDeliveries:
    async def test_released_savepoint_queues_nothing_until_the_outer_commit(self, real_session: AsyncSession):
        with patch(_APPLY_ASYNC) as apply_async:
            _queue_deliveries(real_session, 1)
            async with real_session.begin_nested():
                _queue_deliveries(real_session, 2)
            apply_async.assert_not_called()
            await real_session.commit()
        assert _queued(apply_async) == [1, 2]

    async def test_rolled_back_savepoint_queues_only_the_work_outside_it(self, real_session: AsyncSession):
        with patch(_APPLY_ASYNC) as apply_async:
            _queue_deliveries(real_session, 1)
            with pytest.raises(RuntimeError):
                async with real_session.begin_nested():
                    _queue_deliveries(real_session, 2)
                    raise RuntimeError("the nested write failed")
            _queue_deliveries(real_session, 3)
            await real_session.commit()
        assert _queued(apply_async) == [1, 3]

    async def test_nested_savepoints(self, real_session: AsyncSession):
        with patch(_APPLY_ASYNC) as apply_async:
            async with real_session.begin_nested():
                _queue_deliveries(real_session, 1)
                with pytest.raises(RuntimeError):
                    async with real_session.begin_nested():
                        _queue_deliveries(real_session, 2)
                        raise RuntimeError("inner")
                async with real_session.begin_nested():
                    _queue_deliveries(real_session, 3)
            apply_async.assert_not_called()
            await real_session.commit()
        assert _queued(apply_async) == [1, 3]

    async def test_outer_rollback_after_a_released_savepoint_queues_nothing(self, real_session: AsyncSession):
        with patch(_APPLY_ASYNC) as apply_async:
            async with real_session.begin_nested():
                _queue_deliveries(real_session, 1)
            await real_session.rollback()
            await real_session.commit()
        apply_async.assert_not_called()

    async def test_subscription_cache_is_dropped_after_the_outer_commit(self, real_session: AsyncSession):
        with patch.object(webhook_events, "_drop_cached", new=AsyncMock()) as drop:
            async with real_session.begin_nested():
                await webhook_events.invalidate_subscriptions(real_session, 42)
                drop.reset_mock()  # the immediate drop; the second one waits for the commit
            drop.assert_not_called()
            await real_session.commit()
        drop.assert_called_once_with({42})


class TestRollbackFixture:
    async def test_db_session_dispatches_after_a_released_service_savepoint(self, db_session: AsyncSession):
        # A savepoint opened by service code must not leave the test session
        # looking nested, or every later commit would dispatch nothing.
        await db_session.execute(text("SELECT 1"))
        with patch(_APPLY_ASYNC) as apply_async:
            async with db_session.begin_nested():
                _queue_deliveries(db_session, 1)
            assert not db_session.in_nested_transaction()
            await db_session.commit()
            _queue_deliveries(db_session, 2)
            await db_session.commit()
        assert _queued(apply_async) == [1, 2]


class TestAttachmentFiles:
    @pytest.fixture(autouse=True)
    def _upload_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Committed unlinks only touch files under the upload directory.
        monkeypatch.setattr(attachment_service, "_get_upload_dir", lambda: tmp_path)

    async def test_file_is_kept_until_the_outer_commit(self, real_session: AsyncSession, tmp_path: Path):
        doomed = tmp_path / "doomed.bin"
        doomed.write_bytes(b"x")
        async with real_session.begin_nested():
            unlink_after_commit(real_session, [doomed])
        assert doomed.exists()
        await real_session.commit()
        assert not doomed.exists()

    async def test_file_of_a_rolled_back_savepoint_is_kept(self, real_session: AsyncSession, tmp_path: Path):
        kept = tmp_path / "kept.bin"
        kept.write_bytes(b"x")
        with pytest.raises(RuntimeError):
            async with real_session.begin_nested():
                unlink_after_commit(real_session, [kept])
                raise RuntimeError("the delete failed")
        await real_session.commit()
        assert kept.exists()

    async def test_outer_rollback_keeps_the_file(self, real_session: AsyncSession, tmp_path: Path):
        kept = tmp_path / "kept.bin"
        kept.write_bytes(b"x")
        async with real_session.begin_nested():
            unlink_after_commit(real_session, [kept])
        await real_session.rollback()
        await real_session.commit()
        assert kept.exists()


class TestIndexTasks:
    async def test_embedding_task_waits_for_the_outer_commit(self, real_session: AsyncSession):
        with patch.object(search_index_service, "dispatch_embedding") as dispatch:
            real_session.info.setdefault(search_index_service._PENDING_KEY, set()).add(("issue", 1))
            async with real_session.begin_nested():
                pass
            dispatch.assert_not_called()
            await real_session.commit()
        dispatch.assert_called_once_with({("issue", 1)})

    async def test_entity_link_task_waits_for_the_outer_commit(self, real_session: AsyncSession):
        with patch.object(entity_link_index, "dispatch_entity_links") as dispatch:
            real_session.info.setdefault(entity_link_index._PENDING_KEY, set()).add(("issue", 1))
            async with real_session.begin_nested():
                pass
            dispatch.assert_not_called()
            await real_session.commit()
        dispatch.assert_called_once_with({("issue", 1)})


def _boom(items: list[int]) -> None:
    raise RuntimeError("broker down")


# Module level: each queue registers its session listeners for good.
_failing: AfterCommitQueue[int] = AfterCommitQueue("test_after_commit_failing", _boom)


class TestAfterCommitQueue:
    async def test_dispatch_failure_does_not_fail_the_commit(self, real_session: AsyncSession, caplog):
        _failing.append(real_session, 1)
        await real_session.commit()
        assert _failing.pending(real_session) == []
        assert "test_after_commit_failing" in caplog.text
