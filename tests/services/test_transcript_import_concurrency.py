"""Two imports into one meeting at once end with one consistent transcript.

The import takes the meeting's row lock after parsing, so the second waits
for the first to commit and then continues its numbering: number ranges
never interleave, and two replaces leave exactly one of the two files.

Needs two real connections, so the rows are committed for real and deleted
at the end (``serial``).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage, Speaker
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.meeting_conversation import conversation_of
from tests.factories.meeting import add_meeting, conversation_id_of
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


def _file(speaker: str, count: int) -> bytes:
    passages = [
        {"speaker": speaker, "start_ms": i * 1000, "end_ms": i * 1000 + 500, "text": f"{speaker} {i}"}
        for i in range(count)
    ]
    return json.dumps({"passages": passages}).encode()


async def _run(db_engine: AsyncEngine, meeting_id: int, admin_id: int, upload: TranscriptUpload) -> int:
    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        meeting = await session.get(Meeting, meeting_id)
        actor = await session.get(User, admin_id)
        assert meeting is not None and actor is not None
        out = await TranscriptService().import_(session, await conversation_of(session, meeting), actor, upload)
        await asyncio.sleep(0.05)  # hold the meeting's row lock while the other import waits
        await session.commit()
        return out.first_number


async def _stored(db_engine: AsyncEngine, meeting_id: int) -> list[tuple[int, int, str]]:
    async with AsyncSession(db_engine) as check:
        rows = await check.execute(
            select(Passage.number, Passage.position, Speaker.label)
            .join(Speaker, Speaker.id == Passage.speaker_id)
            .where(Passage.conversation_id == conversation_id_of(meeting_id))
            .order_by(Passage.position)
        )
        return [tuple(r) for r in rows.all()]  # type: ignore[misc]


@pytest.mark.parametrize("mode", ["append", "replace"])
async def test_two_imports_at_once_never_interleave(db_engine: AsyncEngine, realtime_recorder, mode: str) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="TRC", identifier="trc")
        admin = AdminUserFactory.build(login="trc_admin", status="active")
        setup.add_all([project, admin])
        await setup.flush()
        setup.add(EnabledModule(project_id=project.id, name="meetings"))
        meeting = await add_meeting(setup, project_id=project.id, number=1, author_id=admin.id)
        await setup.commit()

    try:
        firsts = await asyncio.gather(
            _run(db_engine, meeting.id, admin.id, TranscriptUpload(content=_file("Alex Kim", 3), mode=mode)),
            _run(db_engine, meeting.id, admin.id, TranscriptUpload(content=_file("Priya Nair", 2), mode=mode)),
        )
        stored = await _stored(db_engine, meeting.id)
        assert sorted(firsts) in ([1, 4], [1, 3])
        if mode == "append":
            assert [(n, p) for n, p, _label in stored] == [(i, i) for i in range(1, 6)]
            labels = [label for _n, _p, label in stored]
            # Each file's passages are one contiguous run.
            assert labels in (["Alex Kim"] * 3 + ["Priya Nair"] * 2, ["Priya Nair"] * 2 + ["Alex Kim"] * 3)
        else:
            labels = {label for _n, _p, label in stored}
            assert len(labels) == 1
            later = max(firsts)
            assert [n for n, _p, _label in stored] == list(range(later, later + len(stored)))
            assert [p for _n, p, _label in stored] == list(range(1, len(stored) + 1))
        async with AsyncSession(db_engine) as check:
            sequence = await check.scalar(
                select(Conversation.passage_sequence).where(Conversation.id == meeting.conversation_id)
            )
        assert sequence == 5
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Conversation).where(Conversation.project_id == project.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.commit()
