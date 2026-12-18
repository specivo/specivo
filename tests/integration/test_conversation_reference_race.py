"""A member row stored while its user is deleted goes with the user: the delete waits for the writer.

A writer that stores a user id in ``conv`` (``replace_members``, a speaker
mapping) first locks the user's row ``FOR KEY SHARE``. A delete of that user
then waits for the writer to commit, and clears ``conv`` after its own
``DELETE`` (``specivo.services.conversation_references``), so it sees the
row the writer stored. Two connections, committed for real (``serial``);
the rows are deleted at the end.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.models.user import User
from specivo.testing.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_PROJECT = 9_158_000


async def test_a_member_stored_while_the_user_is_deleted_goes_with_the_user(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        user = UserFactory.build()
        setup.add(user)
        await setup.flush()
        conversation = await conversations.create(
            setup, project_id=_PROJECT, kind=conversations.KIND_MEETING, number=1, title="Roster race"
        )
        await setup.commit()
        user_id, conversation_id = user.id, conversation.id
    try:
        async with AsyncSession(db_engine) as writer, AsyncSession(db_engine) as deleter:
            await conversations.replace_members(
                writer,
                conversation_id,
                access=conversations.ACCESS_PROJECT,
                origin=conversations.ORIGIN_MEETING_ROSTER,
                roles={user_id: "member"},
            )
            await deleter.execute(text("SET lock_timeout = '20s'"))
            target = await deleter.get(User, user_id)
            assert target is not None

            async def delete_user() -> None:
                await deleter.delete(target)
                await deleter.flush()
                await deleter.commit()

            deleting = asyncio.create_task(delete_user())
            await asyncio.sleep(0.5)
            assert not deleting.done()  # the delete waits for the writer's lock on the user
            await writer.commit()
            await asyncio.wait_for(deleting, timeout=30)

        async with db_engine.connect() as conn:
            left = await conn.scalar(
                text("SELECT count(*) FROM conv.conversation_members WHERE user_id = :u"), {"u": user_id}
            )
        assert left == 0
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.conversations WHERE project_id = :p"), {"p": _PROJECT})
            await conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})


async def test_a_member_of_a_user_deleted_first_is_not_stored(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        user = UserFactory.build()
        setup.add(user)
        await setup.flush()
        conversation = await conversations.create(
            setup, project_id=_PROJECT, kind=conversations.KIND_MEETING, number=2, title="Roster race"
        )
        await setup.commit()
        user_id, conversation_id = user.id, conversation.id
    try:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        async with AsyncSession(db_engine) as writer:
            await conversations.replace_members(
                writer,
                conversation_id,
                access=conversations.ACCESS_PROJECT,
                origin=conversations.ORIGIN_MEETING_ROSTER,
                roles={user_id: "member"},
            )
            await writer.commit()
        async with db_engine.connect() as conn:
            left = await conn.scalar(
                text("SELECT count(*) FROM conv.conversation_members WHERE user_id = :u"), {"u": user_id}
            )
        assert left == 0
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.conversations WHERE project_id = :p"), {"p": _PROJECT})


async def test_a_writer_takes_row_exclusive_on_conversations_before_any_passage(db_engine: AsyncEngine) -> None:
    """The table lock a partition step's SHARE ROW EXCLUSIVE conflicts with: writer and step meet there first."""
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        conversation = await conversations.create(
            setup, project_id=_PROJECT, kind=conversations.KIND_MEETING, number=3, title="Lock order"
        )
        await setup.commit()
    try:
        async with AsyncSession(db_engine) as writer:
            await conversations.lock(writer, conversation)
            modes = set(
                await writer.scalars(
                    text(
                        "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid()"
                        " AND relation = 'conv.conversations'::regclass AND granted"
                    )
                )
            )
            await writer.rollback()
        assert "RowExclusiveLock" in modes
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(text("DELETE FROM conv.conversations WHERE project_id = :p"), {"p": _PROJECT})
