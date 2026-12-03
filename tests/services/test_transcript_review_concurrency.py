"""A split and an edit of the same passage in two sessions at once: one wins, the other gets 409.

Both read the passage's ``lock_version`` first, as two reviewers' pages would.
Every review operation takes the meeting's row lock, so the second waits for
the first to commit, then finds the passage changed and answers 409
``conflict_lock_version``. The transcript afterwards is exactly the winner's
result: numbers unique, positions contiguous, one revision row.

Needs two real connections, so the rows are committed for real and deleted
at the end (``serial``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage, PassageRevision
from specivo.conversations.schemas.transcript_review import PassageEditIn, PassageSplitIn
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.core.exceptions import AppError
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.meeting_conversation import conversation_of
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]

_review = TranscriptReviewService()

Operation = Callable[[AsyncSession, Meeting, User, int], Awaitable[object]]


async def _split(session: AsyncSession, meeting: Meeting, actor: User, lock: int) -> object:
    return await _review.split(
        session, await conversation_of(session, meeting), 2, PassageSplitIn(at=15, lock_version=lock), actor
    )


async def _edit(session: AsyncSession, meeting: Meeting, actor: User, lock: int) -> object:
    return await _review.edit(
        session,
        await conversation_of(session, meeting),
        2,
        PassageEditIn(lock_version=lock, text="We ship Monday."),
        actor,
    )


async def _run(db_engine: AsyncEngine, meeting_id: int, admin_id: int, lock: int, operation: Operation) -> str:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        meeting = await session.get(Meeting, meeting_id)
        actor = await session.get(User, admin_id)
        assert meeting is not None and actor is not None
        try:
            await operation(session, meeting, actor, lock)
        except AppError as exc:
            await session.rollback()
            return exc.code
        await asyncio.sleep(0.05)  # hold the meeting's row lock while the other one waits
        await session.commit()
        return "ok"


@pytest.mark.parametrize("first", ["split", "edit"])
async def test_split_and_edit_of_one_passage_at_once(db_engine: AsyncEngine, realtime_recorder, first: str) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="TRQ", identifier="trq")
        admin = AdminUserFactory.build(login="trq_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="meetings"))
        meeting = await add_meeting(setup, project_id=project.id, number=1, author_id=admin.id)
        await setup.commit()
        content = json.dumps(
            {
                "passages": [
                    {"speaker": "Alex Kim", "start_ms": 0, "end_ms": 4000, "text": "Good morning."},
                    {"speaker": "Alex Kim", "start_ms": 4000, "end_ms": 8000, "text": "We ship Friday. Tests first."},
                    {"speaker": "Priya Nair", "start_ms": 8000, "end_ms": 9000, "text": "Agreed."},
                ]
            }
        ).encode()
        await TranscriptService().import_(
            setup, await conversation_of(setup, meeting), admin, TranscriptUpload(content=content)
        )
        await setup.commit()
        lock = await setup.scalar(
            select(Passage.lock_version).where(Passage.conversation_id == meeting.conversation_id, Passage.number == 2)
        )
        assert lock is not None

    operations: dict[str, Operation] = {"split": _split, "edit": _edit}
    second = "edit" if first == "split" else "split"
    try:
        results = await asyncio.gather(
            _run(db_engine, meeting.id, admin.id, lock, operations[first]),
            _run(db_engine, meeting.id, admin.id, lock, operations[second]),
        )
        assert sorted(results) == ["conflict_lock_version", "ok"]
        winner = first if results[0] == "ok" else second
        async with AsyncSession(db_engine) as check:
            stored = (
                await check.execute(
                    select(Passage.number, Passage.position, Passage.text)
                    .where(Passage.conversation_id == meeting.conversation_id)
                    .order_by(Passage.position)
                )
            ).all()
            actions = list(
                (
                    await check.execute(
                        select(PassageRevision.action)
                        .where(PassageRevision.conversation_id == meeting.conversation_id)
                        .order_by(PassageRevision.seq)
                    )
                ).scalars()
            )
        if winner == "split":
            assert [tuple(r) for r in stored] == [
                (1, 1, "Good morning."),
                (2, 2, "We ship Friday."),
                (4, 3, "Tests first."),
                (3, 4, "Agreed."),
            ]
            assert actions == ["import", "split"]
        else:
            assert [tuple(r) for r in stored] == [(1, 1, "Good morning."), (2, 2, "We ship Monday."), (3, 3, "Agreed.")]
            assert actions == ["import", "edit_text"]
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Conversation).where(Conversation.project_id == project.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.commit()
