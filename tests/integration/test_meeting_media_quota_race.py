"""Two recording uploads to different meetings of one project, each fitting the quota alone: only one is stored.

The final quota check (``meeting_media_limits.check_stored``) runs under the
meeting's row lock, which two meetings do not share, so it also takes the
project's quota lock until the transaction ends. The second upload must
wait for the first to commit and then count its file.

The transactions run on real connections with committed data, so the test
is ``serial`` and removes its rows at the end. The interleaving is forced:
the first upload holds its lock at a known point, and the second is seen
waiting on an advisory lock (``pg_locks``) before the first commits.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.meeting_media_limits import GB, check_stored
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: The test fails rather than hangs if a lock is never released or never waited on.
TIMEOUT = 20
#: Each upload alone fits a 1 GB quota; both together do not.
SIZE = 600 * 1024 * 1024


@dataclass
class Cast:
    project_id: int
    user_id: int
    meetings: tuple[int, int]


@pytest_asyncio.fixture
async def cast(db_engine: AsyncEngine) -> AsyncIterator[Cast]:
    tag = uuid.uuid4().hex[:6]
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        project = ProjectFactory.build(key=f"MQR{tag.upper()}", identifier=f"mqr-{tag}", name=f"MQR {tag}")
        user = UserFactory.build(login=f"mqr_author_{tag}", display_name="MQR author", status="active")
        session.add_all([project, user])
        await session.flush()
        first = await add_meeting(session, project_id=project.id, number=1, author_id=user.id)
        second = await add_meeting(session, project_id=project.id, number=2, author_id=user.id)
        await session.commit()
        ids = Cast(project.id, user.id, (first.id, second.id))
    try:
        yield ids
    finally:
        async with AsyncSession(db_engine) as session:
            await session.execute(delete(Conversation).where(Conversation.project_id == ids.project_id))
            await session.execute(delete(Meeting).where(Meeting.project_id == ids.project_id))
            await session.execute(
                delete(Attachment).where(
                    Attachment.container_type == MEETING_CONTAINER, Attachment.container_id.in_(ids.meetings)
                )
            )
            await session.execute(delete(Project).where(Project.id == ids.project_id))
            await session.execute(delete(User).where(User.id == ids.user_id))
            await session.commit()


async def _waits_on_advisory_lock(engine: AsyncEngine, pid: int) -> None:
    async with engine.connect() as conn:
        for _ in range(TIMEOUT * 20):
            waiting = await conn.scalar(
                text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' AND NOT granted"),
                {"pid": pid},
            )
            if waiting:
                return
            await asyncio.sleep(0.05)
    pytest.fail(f"backend {pid} never waited on an advisory lock")


async def _store(session: AsyncSession, cast: Cast, index: int, directory: Path) -> None:
    """What ``MeetingMediaService.store`` does around the check: lock the meeting, check, take the file."""
    meeting = await session.scalar(select(Meeting).where(Meeting.id == cast.meetings[index]).with_for_update())
    assert meeting is not None
    await check_stored(session, meeting, SIZE, directory)
    attachment = Attachment(
        container_type=MEETING_CONTAINER,
        container_id=meeting.id,
        filename=f"call-{index}.mp3",
        disk_filename=f"meeting-media/race-{uuid.uuid4().hex}.mp3",
        content_type="audio/mpeg",
        filesize=SIZE,
        author_id=cast.user_id,
    )
    session.add(attachment)
    await session.flush()
    meeting.media_attachment_id = attachment.id
    await session.flush()


async def test_two_parallel_uploads_cannot_both_take_the_last_room(
    cast: Cast, db_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_project_quota_gb", 1)
    monkeypatch.setattr(get_settings(), "meeting_media_min_free_gb", 0)
    assert SIZE <= GB < 2 * SIZE
    async with AsyncSession(db_engine, expire_on_commit=False) as first, AsyncSession(db_engine) as second:
        await _store(first, cast, 0, tmp_path)  # holds the project's quota lock, not committed yet
        second_pid = int(await second.scalar(text("SELECT pg_backend_pid()")) or 0)
        racing = asyncio.create_task(_store(second, cast, 1, tmp_path))
        try:
            await _waits_on_advisory_lock(db_engine, second_pid)
            await first.commit()
            with pytest.raises(AppError) as refused:
                await asyncio.wait_for(racing, TIMEOUT)
        finally:
            if not racing.done():
                racing.cancel()
        assert refused.value.code == "media_quota_exceeded"
        assert refused.value.status_code == 413
        await second.rollback()
    async with AsyncSession(db_engine) as check:
        stored = await check.scalars(select(Meeting.media_attachment_id).where(Meeting.id.in_(cast.meetings)))
        assert sorted(x is not None for x in stored) == [False, True]
