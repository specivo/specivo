"""The rechecks under a lock (a transcript import, a meeting write) read the project's modules afresh.

The session's module answers are cached (``enabled_module_cache``); the
recheck under the meeting's lock must not reuse the answer ``authorize`` got.
"Another session switched the module off meanwhile" is simulated by a write on
the session's raw connection, which the session's own cache invalidation
cannot see.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.meeting import Meeting
from specivo.services import meeting_access, transcript_access
from specivo.services.permission_service import Permission, is_module_enabled
from tests.integration.meeting_world import World, build_world, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "TRMO")


async def _switch_off_elsewhere(db: AsyncSession, project_id: int, module: str) -> None:
    # On the connection, not through the session: no session event sees it, as with another session's write.
    connection = await db.connection()
    await connection.execute(
        text("DELETE FROM enabled_modules WHERE project_id = :project_id AND name = :name"),
        {"project_id": project_id, "name": module},
    )


async def test_the_recheck_refuses_once_the_meetings_module_is_off(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = int((await create_meeting(client, world, "author"))["number"])
    author = world.user("author")
    project, meeting = await transcript_access.authorize(db_session, world.project.key, number, author)
    assert meeting.number == number

    await _switch_off_elsewhere(db_session, project.id, "meetings")
    # The session still holds the answer it read: the cache alone would say "on".
    assert await is_module_enabled(db_session, project.id, "meetings")

    with pytest.raises(NotFoundError):
        await transcript_access.recheck(db_session, project.id, number, author)


async def test_the_recheck_passes_while_the_module_stays_on(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = int((await create_meeting(client, world, "author"))["number"])
    author = world.user("author")
    project, _meeting = await transcript_access.authorize(db_session, world.project.key, number, author)
    assert (await transcript_access.recheck(db_session, project.id, number, author)).number == number


async def test_a_meeting_writes_recheck_refuses_once_the_meetings_module_is_off(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = int((await create_meeting(client, world, "author"))["number"])
    author = world.user("author")
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None
    # The route's check filled the session's answers; the module goes off before the row lock.
    assert await is_module_enabled(db_session, world.project.id, "meetings")
    await meeting_access.recheck_under_lock(db_session, author, Permission.MANAGE_MEETINGS, meeting)

    await _switch_off_elsewhere(db_session, world.project.id, "meetings")
    with pytest.raises(NotFoundError):
        await meeting_access.recheck_under_lock(db_session, author, Permission.MANAGE_MEETINGS, meeting)
