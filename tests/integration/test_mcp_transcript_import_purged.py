"""``specivo_import_transcript`` over a meeting with a purged redaction: refused, dry run included.

The redaction and its purge are real (the review service, as an
administrator signed in in a browser). Every MCP caller is then refused with
``transcript_purged_redactions``, whatever the flags and the mode; a dry run
answers the same refusal instead of a report. Even a caller who may undo
redactions (stood in with ``may_undo``) is refused: the purge rule does not
depend on who asks. A refused import stores nothing and is audited; the
dry run stores nothing either.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import PassageRedaction
from specivo.conversations.schemas.transcript_review import PassageRedactIn, PassageRedactionPurgeIn
from specivo.conversations.services import transcript_service
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_import_transcript
from specivo.models.meeting import Meeting
from specivo.services import acting_principal
from specivo.services.meeting_conversation import conversation_of
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    passage_count,
    plain_transcript,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, build_world, forget_audit_throttle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

REF = "meeting:MTP/1"
PURGED = "transcript_purged_redactions"
_review = TranscriptReviewService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    """Meeting 1 with three passages, passage 2 redacted and the redaction purged."""
    w = await build_world(db_session, "MTP")
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MTP",
        title="Release sync",
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
    )
    content = plain_transcript(3, extra={2: "The vault code is 4417."})
    await call(w, "author", specivo_import_transcript, ref=REF, content=content, dry_run=False)
    meeting = await db_session.scalar(select(Meeting).where(Meeting.project_id == w.project.id, Meeting.number == 1))
    assert meeting is not None
    admin = w.user("admin")
    with acting_principal.signed_in(admin.id):
        conversation = await conversation_of(db_session, meeting)
        await _review.redact(db_session, conversation, 2, PassageRedactIn(), admin)
        redaction = await db_session.scalar(
            select(PassageRedaction).where(PassageRedaction.conversation_id == conversation.id)
        )
        assert redaction is not None
        await _review.purge_redaction(
            db_session, conversation, redaction.id, PassageRedactionPurgeIn(confirm=True), admin
        )
    await db_session.commit()
    return w


@pytest.fixture
def may_undo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the caller undo redactions, as only an administrator in a browser may (never over MCP)."""
    monkeypatch.setattr(transcript_service.redaction_undo, "can_undo", lambda _actor: True)


@pytest.mark.parametrize("who", ["author", "admin", "agent_for_author"])
@pytest.mark.parametrize("mode", ["replace", "append"])
async def test_no_mcp_caller_imports_over_a_purged_redaction(
    db_session: AsyncSession, world: World, who: str, mode: str
) -> None:
    await forget_audit_throttle()
    message = await refused_fresh(
        db_session,
        world,
        who,
        specivo_import_transcript,
        ref=REF,
        content=plain_transcript(2, extra={1: "The vault code is 4417."}),
        mode=mode,
        force_links=True,
        force_redactions=True,
        dry_run=False,
    )

    assert "purged" in message, message
    assert await passage_count(db_session, world, 1) == 3
    rows = await audit_rows(db_session, world.user(who).id, "meeting_transcript_import_refused")
    assert [r.details["code"] for r in rows] == [PURGED]
    assert (rows[0].details["mode"], rows[0].details["force_redactions"]) == (mode, True)
    assert "4417" not in str(rows[0].details)


@pytest.mark.usefixtures("may_undo")
async def test_the_undo_right_does_not_lift_the_purge_rule(db_session: AsyncSession, world: World) -> None:
    await forget_audit_throttle()
    message = await refused_fresh(
        db_session,
        world,
        "admin",
        specivo_import_transcript,
        ref=REF,
        content=plain_transcript(2),
        mode="append",
        force_redactions=True,
        dry_run=False,
    )

    assert "purged" in message, message
    assert await passage_count(db_session, world, 1) == 3


async def test_a_dry_run_reports_the_refusal(db_session: AsyncSession, world: World) -> None:
    message = await refused_fresh(
        db_session, world, "author", specivo_import_transcript, ref=REF, content=plain_transcript(2), mode="append"
    )

    assert "purged" in message and "Dry run" not in message, message
    assert await passage_count(db_session, world, 1) == 3
