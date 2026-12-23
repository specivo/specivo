"""Undoing a redaction against the database: what it gives back, what it keeps hidden, who may do it.

The world is the purge tests' one: passage 2 said the secret twice (misheard,
then corrected by an edit), so the history holds it too. An undo gives the
passage and its history their text back for every reader, except history rows
another redaction still covers; words with no place left in the passage stay
readable on the ``unredact`` row; a purged redaction cannot be undone; only an
instance administrator in a browser session may undo; the audit event holds
no text.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageRedactIn,
    PassageRedactionPurgeIn,
    PassageRedactionUndoIn,
    PassageRevisionOut,
)
from specivo.conversations.services import transcript_redaction
from specivo.conversations.services.passage_revisions import RevisionReader
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.core.exceptions import AppError
from specivo.models.meeting import Meeting
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.meeting_conversation import conversation_of
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_review = TranscriptReviewService()
_import = TranscriptService()

SECRET = "Juniper 7741"
MISHEARD = "june ip her seventy seven forty one"
ROOM = "Saffron Hall"
ROWS = [
    ("Alex Kim", 0, 4_000, "Good morning."),
    ("Priya Nair", 4_000, 9_000, f"The vault code is {MISHEARD} and we meet in {ROOM}."),
    ("Somchai Jaidee", 9_000, 14_000, "We ship on Friday."),
]
FIXED = f"The vault code is {SECRET} and we meet in {ROOM}."


@pytest.fixture
async def world(db_session: AsyncSession) -> tuple[Project, User, User, User, Meeting]:
    """Passage 2 said the secret (misheard, then corrected); an admin, a reviewer and a project administrator."""
    return await build_world(db_session)


async def build_world(
    db_session: AsyncSession, rows: list[tuple[str, int, int, str]] | None = None, **meeting_values: Any
) -> tuple[Project, User, User, User, Meeting]:
    """The world of :func:`world`; *rows* replace :data:`ROWS` and *meeting_values* go to the meeting factory."""
    project = ProjectFactory.build(key="TRU", identifier="tru")
    admin = AdminUserFactory.build(login="tru_admin", status="active")
    reviewer = UserFactory.build(login="tru_reviewer", status="active")
    manager = UserFactory.build(login="tru_manager", status="active")
    db_session.add_all([project, admin, reviewer, manager])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    review_role = Role(
        name="TRU Reviewer", permissions=["view_meetings", "manage_meetings"], builtin=0, issues_visibility="default"
    )
    manager_role = Role(name="TRU Manager", permissions=["*"], builtin=0, issues_visibility="default")
    db_session.add_all([review_role, manager_role])
    members = [Member(project_id=project.id, user_id=reviewer.id), Member(project_id=project.id, user_id=manager.id)]
    db_session.add_all(members)
    await db_session.flush()
    db_session.add_all(
        [
            MemberRole(member_id=members[0].id, role_id=review_role.id),
            MemberRole(member_id=members[1].id, role_id=manager_role.id),
        ]
    )
    meeting = await add_meeting(
        db_session, project_id=project.id, number=1, author_id=admin.id, title="Vault sync", **meeting_values
    )
    await db_session.commit()
    clear_role_cache(db_session)
    conversation = await conversation_of(db_session, meeting)
    passages = [{"speaker": s, "start_ms": a, "end_ms": b, "text": t} for s, a, b, t in (rows or ROWS)]
    content = json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()
    await _import.import_(db_session, conversation, admin, TranscriptUpload(content=content))
    await db_session.commit()
    await _edit(db_session, meeting, admin, 2, FIXED)
    return project, admin, reviewer, manager, meeting


async def _lock(db: AsyncSession, meeting: Meeting, number: int) -> int:
    value = await db.scalar(
        select(Passage.lock_version).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    assert value is not None
    return int(value)


async def _text(db: AsyncSession, meeting: Meeting, number: int) -> str | None:
    return await db.scalar(
        select(Passage.text).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )


async def _edit(db: AsyncSession, meeting: Meeting, actor: User, number: int, words: str) -> None:
    body = PassageEditIn(lock_version=await _lock(db, meeting, number), text=words)
    await _review.edit(db, await conversation_of(db, meeting), number, body, actor)
    await db.commit()


async def _redact(
    db: AsyncSession, meeting: Meeting, actor: User, words: str | None, number: int = 2
) -> PassageRedaction:
    """Redact *words* of passage *number*; None: the whole number (its history only, when it is gone)."""
    if words is None:
        body = PassageRedactIn()
    else:
        start = str(await _text(db, meeting, number)).index(words)
        body = PassageRedactIn(start=start, end=start + len(words), lock_version=await _lock(db, meeting, number))
    with acting_principal.signed_in(actor.id):
        await _review.redact(db, await conversation_of(db, meeting), number, body, actor)
    await db.commit()
    found = await db.scalar(
        select(PassageRedaction)
        .join(
            PassageRevision,
            (PassageRevision.kind == PassageRedaction.kind) & (PassageRevision.id == PassageRedaction.revision_id),
        )
        .where(PassageRedaction.conversation_id == meeting.conversation_id)
        .order_by(PassageRevision.seq.desc())
        .limit(1)
    )
    assert found is not None
    return found


async def _undo(db: AsyncSession, meeting: Meeting, actor: User, redaction: PassageRedaction, **body: Any) -> Any:
    data = PassageRedactionUndoIn(**({"confirm": True} | body))
    with acting_principal.signed_in(actor.id):
        out = await _review.undo_redaction(db, await conversation_of(db, meeting), redaction.id, data, actor)
    await db.commit()
    return out


async def _history(db: AsyncSession, meeting: Meeting, reader: User) -> list[PassageRevisionOut]:
    with acting_principal.signed_in(reader.id):
        rows, _total = await RevisionReader().list_for_reader(db, await conversation_of(db, meeting), reader)
    return rows


async def _dumped(db: AsyncSession, meeting: Meeting, reader: User) -> str:
    """The whole history as *reader* reads it, as JSON."""
    return json.dumps([r.model_dump(mode="json") for r in await _history(db, meeting, reader)])


async def _edit_row(db: AsyncSession, meeting: Meeting, reader: User) -> PassageRevisionOut:
    return next(r for r in await _history(db, meeting, reader) if r.action == "edit_text")


async def _undo_events(db: AsyncSession, project: Project) -> list[SecurityAuditLog]:
    rows = await db.execute(
        only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.project_id == project.id,
                SecurityAuditLog.event_type == "meeting_transcript_redaction_undone",
            )
        )
    )
    return list(rows.scalars())


async def _redactions(db: AsyncSession, meeting: Meeting) -> list[PassageRedaction]:
    found = await db.scalars(
        select(PassageRedaction).where(PassageRedaction.conversation_id == meeting.conversation_id)
    )
    return list(found)


async def test_an_undo_gives_the_passage_and_its_history_back_to_every_reader(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    project, admin, reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM}."
    assert (await _edit_row(db_session, meeting, reviewer)).redacted is True

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.restored_revisions, out.kept_revisions) == (True, 1, 0)
    assert out.redaction_id == redaction.id and out.passage_number == 2
    assert await _text(db_session, meeting, 2) == FIXED
    # A reader who could never see redacted text reads the history as it was.
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.old_text, edit.new_text, edit.redacted) == (ROWS[1][3], FIXED, False)
    # The redaction and its kept originals are gone; the redact row stays, marked, and an unredact row follows.
    assert await _redactions(db_session, meeting) == []
    originals = await db_session.scalars(
        select(PassageRevisionOriginal).where(PassageRevisionOriginal.conversation_id == meeting.conversation_id)
    )
    assert list(originals) == []
    assert not await transcript_redaction.has_redactions(db_session, meeting.conversation_id)
    history = await _history(db_session, meeting, reviewer)
    redact = next(r for r in history if r.action == "redact")
    assert (redact.details or {}).get("undone") is True
    unredact = history[-1]
    assert unredact.action == "unredact" and unredact.id == out.revision_id and unredact.new_text is None
    assert isinstance((unredact.details or {}).get("redact_seq"), int)
    assert {k: v for k, v in (unredact.details or {}).items() if k != "redact_seq"} == {
        "numbers": [2],
        "redaction_id": str(redaction.id),
        "restored_revisions": 1,
        "kept_revisions": 0,
        "span_placed": True,
        "unplaced": None,
    }
    assert unredact.user is not None and unredact.user.id == admin.id

    events = await _undo_events(db_session, project)
    assert len(events) == 1
    details = events[0].details
    assert details["redaction_id"] == str(redaction.id) and details["passage_number"] == 2
    assert details["revision_id"] == str(redaction.revision_id)
    assert details["unredact_revision_id"] == str(out.revision_id)
    assert (details["restored_revisions"], details["kept_revisions"], details["span_placed"]) == (1, 0, True)
    dumped = json.dumps(details)
    for word in ("vault", "Juniper", "7741", "june", "start", "end", "text"):
        assert word not in dumped, word


async def test_a_row_another_redaction_also_hides_stays_hidden(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    second = await _redact(db_session, meeting, admin, ROOM)

    out = await _undo(db_session, meeting, admin, first)

    # The span comes back; the earlier version stays hidden, for the second redaction covers the passage too.
    assert (out.span_placed, out.restored_revisions, out.kept_revisions) == (True, 0, 1)
    assert await _text(db_session, meeting, 2) == f"The vault code is {SECRET} and we meet in [redacted]."
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.old_text, edit.new_text, edit.redacted) == ("[redacted]", "[redacted]", True)
    assert MISHEARD not in await _dumped(db_session, meeting, reviewer)
    # Its kept original passed to the second redaction, which reaches it when undone in turn.
    originals = list(
        await db_session.scalars(
            select(PassageRevisionOriginal).where(PassageRevisionOriginal.conversation_id == meeting.conversation_id)
        )
    )
    assert [o.redaction_id for o in originals] == [second.id]

    again = await _undo(db_session, meeting, admin, second)

    assert (again.span_placed, again.restored_revisions, again.kept_revisions) == (True, 1, 0)
    assert await _text(db_session, meeting, 2) == FIXED
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.old_text, edit.new_text, edit.redacted) == (ROWS[1][3], FIXED, False)


async def test_words_with_no_place_left_stay_readable_on_the_unredact_row(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    project, admin, reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    # An edit takes the placeholder out: there is nowhere to put the words back.
    rewritten = f"The vault code changed; we meet in {ROOM}."
    await _edit(db_session, meeting, admin, 2, rewritten)

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.unplaced) == (False, "shown")
    assert await _text(db_session, meeting, 2) == rewritten
    unredact = (await _history(db_session, meeting, reviewer))[-1]
    assert unredact.action == "unredact" and unredact.new_text == SECRET and unredact.redacted is False
    assert unredact.details is not None and unredact.details["span_placed"] is False
    events = await _undo_events(db_session, project)
    assert events[0].details["span_placed"] is False and SECRET not in json.dumps(events[0].details)

    # A new redaction of the passage hides those words too.
    await _redact(db_session, meeting, admin, "vault")
    unredact = next(r for r in await _history(db_session, meeting, reviewer) if r.action == "unredact")
    assert (unredact.new_text, unredact.redacted) == ("[redacted]", True)


async def test_the_words_follow_a_placeholder_an_edit_moved(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, _reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _edit(db_session, meeting, admin, 2, f"Code: [redacted], room {ROOM}.")

    out = await _undo(db_session, meeting, admin, redaction)

    assert out.span_placed is True
    assert await _text(db_session, meeting, 2) == f"Code: {SECRET}, room {ROOM}."


async def test_a_history_only_redaction_has_no_span_to_place(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    with acting_principal.signed_in(admin.id):
        await _review.delete(db_session, await conversation_of(db_session, meeting), 3, admin)
    await db_session.commit()
    redaction = await _redact(db_session, meeting, admin, None, number=3)
    deleted = next(r for r in await _history(db_session, meeting, reviewer) if r.action == "delete")
    assert deleted.old_text == "[redacted]"

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.restored_revisions) == (None, 1)
    deleted = next(r for r in await _history(db_session, meeting, reviewer) if r.action == "delete")
    assert (deleted.old_text, deleted.redacted) == (ROWS[2][3], False)


async def test_a_purged_redaction_cannot_be_undone_and_nothing_changes(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    project, admin, _reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _purge(db_session, meeting, admin, redaction)
    before = [(r.action, r.old_text, r.new_text, r.details) for r in await _history(db_session, meeting, admin)]

    with pytest.raises(AppError) as refused:
        await _undo(db_session, meeting, admin, redaction)

    assert (refused.value.code, refused.value.status_code) == ("redaction_purged", 409)
    assert [(r.action, r.old_text, r.new_text, r.details) for r in await _history(db_session, meeting, admin)] == before
    assert len(await _redactions(db_session, meeting)) == 1
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM}."
    assert await _undo_events(db_session, project) == []


async def test_only_a_signed_in_instance_administrator_may_undo_and_only_when_confirmed(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    project, admin, reviewer, manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    conversation = await conversation_of(db_session, meeting)
    confirmed = PassageRedactionUndoIn(confirm=True)

    # Not signed in (an API key, an agent, a task): refused before anything is read.
    with pytest.raises(AppError) as refused:
        await _review.undo_redaction(db_session, conversation, redaction.id, confirmed, admin)
    assert (refused.value.code, refused.value.status_code) == ("api_key_not_allowed", 403)
    # A reviewer who may redact, and a project administrator who may see and purge the text.
    for who in (reviewer, manager):
        with acting_principal.signed_in(who.id), pytest.raises(AppError) as refused:
            await _review.undo_redaction(db_session, conversation, redaction.id, confirmed, who)
        assert (refused.value.code, refused.value.status_code) == ("permission_denied", 403), who.login
    # No confirmation.
    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as refused:
        await _review.undo_redaction(db_session, conversation, redaction.id, PassageRedactionUndoIn(), admin)
    assert (refused.value.code, refused.value.status_code) == ("confirmation_required", 422)
    # Another conversation's redaction id is not found here.
    other = await add_meeting(db_session, project_id=project.id, number=2, author_id=admin.id, title="Other sync")
    await db_session.commit()
    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as refused:
        other_conversation = await conversation_of(db_session, other)
        await _review.undo_redaction(db_session, other_conversation, redaction.id, confirmed, admin)
    assert refused.value.status_code == 404

    assert len(await _redactions(db_session, meeting)) == 1
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM}."
    assert await _undo_events(db_session, project) == []


async def _purge(db: AsyncSession, meeting: Meeting, actor: User, redaction: PassageRedaction) -> None:
    with acting_principal.signed_in(actor.id):
        await _review.purge_redaction(
            db, await conversation_of(db, meeting), redaction.id, PassageRedactionPurgeIn(confirm=True), actor
        )
    await db.commit()


async def _holding(db: AsyncSession, meeting: Meeting, words: str) -> list[str]:
    """Which transcript tables of the meeting still hold *words*, in any text column."""
    cid = meeting.conversation_id
    found = []
    checks = {
        "passages": select(Passage.text).where(Passage.conversation_id == cid),
        "revisions": select(PassageRevision.old_text, PassageRevision.new_text, PassageRevision.details).where(
            PassageRevision.conversation_id == cid
        ),
        "redactions": select(PassageRedaction.text).where(PassageRedaction.conversation_id == cid),
        "originals": select(
            PassageRevisionOriginal.old_text, PassageRevisionOriginal.new_text, PassageRevisionOriginal.details
        ).where(PassageRevisionOriginal.conversation_id == cid),
    }
    for name, query in checks.items():
        rows = (await db.execute(query)).all()
        if words in json.dumps([list(row) for row in rows], default=str):
            found.append(name)
    return found


async def _unredact_row(db: AsyncSession, meeting: Meeting, reader: User, number: int = 1) -> PassageRevisionOut:
    """The *number*-th ``unredact`` row of the history, as *reader* reads it."""
    return [r for r in await _history(db, meeting, reader) if r.action == "unredact"][number - 1]


async def test_words_a_later_redaction_covers_stay_hidden_until_it_is_undone(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    # The second redaction hides a span around the first one's placeholder.
    second = await _redact(db_session, meeting, admin, "code is [redacted] and")
    covered = f"The vault [redacted] we meet in {ROOM}."
    assert await _text(db_session, meeting, 2) == covered

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "hidden")
    assert await _text(db_session, meeting, 2) == covered
    unredact = await _unredact_row(db_session, meeting, reviewer)
    assert (unredact.new_text, unredact.redacted) == ("[redacted]", True)
    assert SECRET not in await _dumped(db_session, meeting, reviewer)
    # An administrator reads them, kept under the covering redaction.
    assert (await _unredact_row(db_session, meeting, admin)).new_text == SECRET
    kept = await db_session.scalar(
        select(PassageRevisionOriginal.redaction_id).where(PassageRevisionOriginal.revision_id == out.revision_id)
    )
    assert kept == second.id

    await _undo(db_session, meeting, admin, second)

    unredact = await _unredact_row(db_session, meeting, reviewer)
    assert (unredact.new_text, unredact.redacted) == (SECRET, False)
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.old_text, edit.new_text, edit.redacted) == (ROWS[1][3], FIXED, False)


async def test_words_a_purged_redaction_covered_are_gone(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    second = await _redact(db_session, meeting, admin, "code is [redacted] and")
    await _purge(db_session, meeting, admin, second)
    # The first redaction still kept its own span until now.
    assert await _holding(db_session, meeting, SECRET) == ["redactions"]

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "purged")
    assert await _holding(db_session, meeting, SECRET) == []
    assert (await _unredact_row(db_session, meeting, admin)).new_text == "[redacted]"
    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == "[redacted]"


async def test_a_later_placeholder_at_the_same_offset_is_not_replaced(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    # An edit drops the first placeholder; a second redaction then leaves its own at the same offset.
    await _edit(db_session, meeting, admin, 2, f"The vault code is Tamarind and we meet in {ROOM}.")
    await _redact(db_session, meeting, admin, "Tamarind")
    second_text = f"The vault code is [redacted] and we meet in {ROOM}."
    assert await _text(db_session, meeting, 2) == second_text

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "hidden")
    assert await _text(db_session, meeting, 2) == second_text
    assert SECRET not in await _dumped(db_session, meeting, reviewer)


async def test_unplaced_words_stay_hidden_while_another_redaction_covers_the_passage(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    second = await _redact(db_session, meeting, admin, ROOM)
    # An edit takes the first placeholder out; the second redaction still hides the passage's lineage.
    await _edit(db_session, meeting, admin, 2, "The vault code changed; we meet in [redacted].")

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "hidden")
    unredact = await _unredact_row(db_session, meeting, reviewer)
    assert (unredact.new_text, unredact.redacted) == ("[redacted]", True)
    assert SECRET not in await _dumped(db_session, meeting, reviewer)
    assert (await _unredact_row(db_session, meeting, admin)).new_text == SECRET

    # A purge of the redaction that keeps them deletes them too.
    await _purge(db_session, meeting, admin, second)
    assert await _holding(db_session, meeting, SECRET) == []


async def test_a_placeholder_a_later_redaction_moved_is_still_found(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, _reviewer, _manager, meeting = world
    room = await _redact(db_session, meeting, admin, ROOM)
    # A later redaction earlier in the text moves the first placeholder.
    await _redact(db_session, meeting, admin, SECRET)

    out = await _undo(db_session, meeting, admin, room)

    assert out.span_placed is True
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM}."


async def test_three_redactions_of_a_passage_are_undone_one_by_one(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    redactions = [await _redact(db_session, meeting, admin, words) for words in ("vault", SECRET, ROOM)]
    assert await _text(db_session, meeting, 2) == "The [redacted] code is [redacted] and we meet in [redacted]."

    placed = [(await _undo(db_session, meeting, admin, redaction)).span_placed for redaction in redactions]

    assert placed == [True, True, True]
    assert await _text(db_session, meeting, 2) == FIXED
    assert not [r for r in await _history(db_session, meeting, reviewer) if r.redacted]


async def test_an_earlier_redaction_does_not_keep_a_later_row_hidden(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    await _redact(db_session, meeting, admin, SECRET)
    later = f"The vault code is [redacted] and we meet in {ROOM} at noon."
    await _edit(db_session, meeting, admin, 2, later)
    room = await _redact(db_session, meeting, admin, ROOM)

    out = await _undo(db_session, meeting, admin, room)

    # The second edit came after the first redaction, which never hid it: it is shown again.
    assert (out.restored_revisions, out.kept_revisions) == (1, 0)
    edits = [r for r in await _history(db_session, meeting, reviewer) if r.action == "edit_text"]
    assert (edits[1].new_text, edits[1].redacted) == (later, False)
    assert edits[0].redacted is True


async def test_a_purged_earlier_redaction_is_not_handed_a_later_row(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    purged = await _redact(db_session, meeting, admin, SECRET)
    await _purge(db_session, meeting, admin, purged)
    later = f"The vault code is [redacted] and we meet in {ROOM} at noon."
    await _edit(db_session, meeting, admin, 2, later)
    room = await _redact(db_session, meeting, admin, ROOM)

    await _undo(db_session, meeting, admin, room)

    edits = [r for r in await _history(db_session, meeting, reviewer) if r.action == "edit_text"]
    assert (edits[1].new_text, edits[1].redacted) == (later, False)
    owners = await db_session.scalars(
        select(PassageRevisionOriginal.redaction_id).where(
            PassageRevisionOriginal.conversation_id == meeting.conversation_id
        )
    )
    assert set(owners) == {purged.id}


async def test_words_kept_through_nested_undos_stay_hidden_while_a_redaction_covers_them(
    db_session: AsyncSession, world: tuple[Project, User, User, User, Meeting]
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    # Three nested redactions: each later one hides a span around the earlier placeholder.
    first = await _redact(db_session, meeting, admin, SECRET)
    second = await _redact(db_session, meeting, admin, "is [redacted] and")
    third = await _redact(db_session, meeting, admin, "code [redacted] we")
    assert await _text(db_session, meeting, 2) == f"The vault [redacted] meet in {ROOM}."

    assert (await _undo(db_session, meeting, admin, first)).unplaced == "hidden"
    await _undo(db_session, meeting, admin, second)

    # The third redaction still covers the first one's words: no ordinary reader gets them.
    assert SECRET not in await _dumped(db_session, meeting, reviewer)
    assert SECRET in await _dumped(db_session, meeting, admin)

    await _purge(db_session, meeting, admin, third)
    assert await _holding(db_session, meeting, SECRET) == []
    assert SECRET not in await _dumped(db_session, meeting, admin)
