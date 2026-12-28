"""Purging a redaction against the database: the hidden words leave every table, administrators included.

The check reads every text and JSON column of every table in schemas
``public`` and ``conv`` (:func:`_tables_holding`), so a copy kept anywhere,
by this feature or one added later, fails it. A purge also empties the
originals another redaction of the same passage kept, since an earlier
version of the passage may hold the purged words; it is idempotent and
audited without text; edits after it never bring the words back.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageRedactIn,
    PassageRedactionPurgeIn,
    PassageSplitIn,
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

#: Unique words, so the table scan finds only this module's rows.
SECRET = "Quillfeather 5093"
MISHEARD = "quill feather fifty ninety three"
ROOM = "Larkspur Hall"
ROWS = [
    ("Alex Kim", 0, 4_000, "Good morning."),
    ("Priya Nair", 4_000, 9_000, f"The vault code is {MISHEARD} and we meet in {ROOM}."),
    ("Somchai Jaidee", 9_000, 14_000, "รหัสคือ น้ำแข็ง ขอบคุณครับ"),
]
FIXED = f"The vault code is {SECRET} and we meet in {ROOM}."


def _canonical() -> bytes:
    passages = [{"speaker": s, "start_ms": a, "end_ms": b, "text": t} for s, a, b, t in ROWS]
    return json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()


@pytest.fixture
async def world(db_session: AsyncSession) -> tuple[Project, User, User, Meeting]:
    """A meeting whose passage 2 said the secret twice (misheard, then corrected); an admin and a reviewer."""
    project = ProjectFactory.build(key="TRP", identifier="trp")
    admin = AdminUserFactory.build(login="trp_admin", status="active")
    reviewer = UserFactory.build(login="trp_reviewer", status="active")
    db_session.add_all([project, admin, reviewer])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    role = Role(
        name="TRP Reviewer", permissions=["view_meetings", "manage_meetings"], builtin=0, issues_visibility="default"
    )
    db_session.add(role)
    member = Member(project_id=project.id, user_id=reviewer.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    meeting = await add_meeting(db_session, project_id=project.id, number=1, author_id=admin.id, title="Vault sync")
    await db_session.commit()
    clear_role_cache(db_session)
    conversation = await conversation_of(db_session, meeting)
    await _import.import_(db_session, conversation, admin, TranscriptUpload(content=_canonical()))
    await db_session.commit()
    lock = await _lock(db_session, meeting, 2)
    await _review.edit(db_session, conversation, 2, PassageEditIn(lock_version=lock, text=FIXED), admin)
    await db_session.commit()
    return project, admin, reviewer, meeting


async def _lock(db: AsyncSession, meeting: Meeting, number: int) -> int:
    value = await db.scalar(
        select(Passage.lock_version).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    assert value is not None
    return int(value)


async def _text(db: AsyncSession, meeting: Meeting, number: int) -> str:
    value = await db.scalar(
        select(Passage.text).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    return str(value)


async def _redact_words(
    db: AsyncSession, meeting: Meeting, actor: User, words: str | None, number: int = 2
) -> PassageRedaction:
    """Redact *words* of passage *number*; None: the whole number (its history only, when it is gone)."""
    if words is None:
        body = PassageRedactIn()
    else:
        start = (await _text(db, meeting, number)).index(words)
        body = PassageRedactIn(start=start, end=start + len(words), lock_version=await _lock(db, meeting, number))
    with acting_principal.signed_in(actor.id):
        await _review.redact(db, await conversation_of(db, meeting), number, body, actor)
    await db.commit()
    # The latest redaction: by its redact row's place in the history (ids and times may tie).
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


async def _purge(db: AsyncSession, meeting: Meeting, actor: User, redaction: PassageRedaction, **body: Any) -> Any:
    data = PassageRedactionPurgeIn(**({"confirm": True} | body))
    with acting_principal.signed_in(actor.id):
        out = await _review.purge_redaction(db, await conversation_of(db, meeting), redaction.id, data, actor)
    await db.commit()
    return out


async def _tables_holding(db: AsyncSession, *needles: str) -> list[str]:
    """Every table of schemas ``public`` and ``conv`` with a text or JSON value that contains one of *needles*."""
    columns = (
        await db.execute(
            text(
                """
                SELECT n.nspname, c.relname, array_agg(quote_ident(a.attname))
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                WHERE n.nspname IN ('public', 'conv') AND c.relkind IN ('r', 'p') AND NOT c.relispartition
                  AND a.atttypid IN ('text'::regtype, 'varchar'::regtype, 'json'::regtype, 'jsonb'::regtype)
                GROUP BY n.nspname, c.relname
                """
            )
        )
    ).all()
    found = []
    for schema, table, names in columns:
        joined = " || ' ' || ".join(f"coalesce({name}::text, '')" for name in names)
        for needle in needles:
            hits = await db.scalar(
                text(f'SELECT count(*) FROM "{schema}"."{table}" WHERE strpos({joined}, :needle) > 0'),
                {"needle": needle},
            )
            # JSON escapes nothing in these words, so a JSON copy is found as plain text too.
            if hits:
                found.append(f"{schema}.{table}: {needle}")
    return found


async def _audit_rows(db: AsyncSession, project: Project) -> list[SecurityAuditLog]:
    rows = await db.execute(
        only_own_audit_rows(
            select(SecurityAuditLog).where(
                SecurityAuditLog.project_id == project.id,
                SecurityAuditLog.event_type == "meeting_transcript_redaction_purged",
            )
        )
    )
    return list(rows.scalars())


async def test_a_purge_leaves_the_words_in_no_table_and_keeps_the_marks(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    project, admin, _reviewer, meeting = world
    redaction = await _redact_words(db_session, meeting, admin, SECRET)
    # Before the purge the hidden words are kept, for administrators.
    assert sorted(await _tables_holding(db_session, SECRET, MISHEARD)) == sorted(
        [
            f"conv.passage_redactions: {SECRET}",
            f"conv.passage_revision_originals: {MISHEARD}",
            f"conv.passage_revision_originals: {SECRET}",
        ]
    )

    out = await _purge(db_session, meeting, admin, redaction)

    assert await _tables_holding(db_session, SECRET, MISHEARD) == []
    assert out.purged_at is not None and out.purged_by is not None and out.purged_by.id == admin.id
    assert (out.text, out.start, out.end) == (None, None, None)
    stored = await db_session.get(PassageRedaction, (redaction.kind, redaction.id), populate_existing=True)
    assert stored is not None and stored.purged_by_id == admin.id
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM}."
    # The redact row stays, marked; hidden rows still read as hidden, to the administrator too.
    marker = await db_session.get(PassageRevision, (redaction.kind, redaction.revision_id), populate_existing=True)
    assert marker is not None and marker.action == "redact" and (marker.details or {}).get("purged") is True
    conversation = await conversation_of(db_session, meeting)
    with acting_principal.signed_in(admin.id):
        history, _total = await RevisionReader().list_for_reader(db_session, conversation, admin)
    edit = next(r for r in history if r.action == "edit_text")
    assert (edit.old_text, edit.new_text, edit.redacted) == ("[redacted]", "[redacted]", True)
    originals = (
        await db_session.scalars(
            select(PassageRevisionOriginal).where(PassageRevisionOriginal.conversation_id == meeting.conversation_id)
        )
    ).all()
    assert originals and all(o.redaction_id == redaction.id for o in originals)

    rows = await _audit_rows(db_session, project)
    assert len(rows) == 1
    details = rows[0].details
    assert details["redaction_id"] == str(redaction.id) and details["passage_number"] == 2
    assert details["revision_id"] == str(redaction.revision_id) and details["purged_revisions"] == 1
    dumped = json.dumps(details)
    assert "vault" not in dumped and "5093" not in dumped and "start" not in dumped and "end" not in dumped


async def test_purging_twice_changes_nothing_the_second_time(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    project, admin, _reviewer, meeting = world
    redaction = await _redact_words(db_session, meeting, admin, SECRET)
    first = await _purge(db_session, meeting, admin, redaction)
    second = await _purge(db_session, meeting, admin, redaction)
    assert second.purged_at == first.purged_at
    assert len(await _audit_rows(db_session, project)) == 1


async def test_a_purge_empties_the_history_another_redaction_of_the_passage_kept(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    _project, admin, _reviewer, meeting = world
    first = await _redact_words(db_session, meeting, admin, SECRET)
    second = await _redact_words(db_session, meeting, admin, ROOM)
    # The first redaction kept the earlier versions, which say the room too.
    assert f"conv.passage_revision_originals: {ROOM}" in await _tables_holding(db_session, ROOM)

    await _purge(db_session, meeting, admin, second)

    assert await _tables_holding(db_session, ROOM) == []
    # The first redaction's own span is still there for administrators, until it is purged too.
    assert await _tables_holding(db_session, SECRET) == [f"conv.passage_redactions: {SECRET}"]
    conversation = await conversation_of(db_session, meeting)
    with acting_principal.signed_in(admin.id):
        listed, _total = await transcript_redaction.list_for_reader(db_session, conversation, admin)
    assert [(r.text, r.purged_at is not None) for r in listed] == [(SECRET, False), (None, True)]

    await _purge(db_session, meeting, admin, first)
    assert await _tables_holding(db_session, SECRET, MISHEARD, ROOM) == []


async def test_edits_after_a_purge_never_bring_the_words_back(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    _project, admin, _reviewer, meeting = world
    redaction = await _redact_words(db_session, meeting, admin, SECRET)
    await _purge(db_session, meeting, admin, redaction)
    conversation = await conversation_of(db_session, meeting)
    lock = await _lock(db_session, meeting, 2)
    edited = f"The vault code is [redacted] and we meet in {ROOM}, at noon."
    await _review.edit(db_session, conversation, 2, PassageEditIn(lock_version=lock, text=edited), admin)
    await _review.split(db_session, conversation, 2, PassageSplitIn(at=len("The vault code is [redacted]")), admin)
    await db_session.commit()
    # A later redaction of the same passage hides the new rows, and finds nothing of the purged words.
    await _redact_words(db_session, meeting, admin, "vault")
    assert await _tables_holding(db_session, SECRET, MISHEARD) == []
    with acting_principal.signed_in(admin.id):
        history, _total = await RevisionReader().list_for_reader(db_session, conversation, admin)
    assert SECRET not in json.dumps([r.model_dump(mode="json") for r in history])


async def test_only_a_signed_in_administrator_may_purge_and_only_when_confirmed(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    project, admin, reviewer, meeting = world
    redaction = await _redact_words(db_session, meeting, admin, SECRET)
    conversation = await conversation_of(db_session, meeting)
    confirmed = PassageRedactionPurgeIn(confirm=True)

    # Not signed in (an API key, an agent, a task): refused before anything is read.
    with pytest.raises(AppError) as refused:
        await _review.purge_redaction(db_session, conversation, redaction.id, confirmed, admin)
    assert refused.value.code == "api_key_not_allowed"

    # A reviewer who may redact but is no administrator.
    with acting_principal.signed_in(reviewer.id), pytest.raises(AppError) as refused:
        await _review.purge_redaction(db_session, conversation, redaction.id, confirmed, reviewer)
    assert refused.value.code == "permission_denied"

    # No confirmation.
    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as refused:
        await _review.purge_redaction(db_session, conversation, redaction.id, PassageRedactionPurgeIn(), admin)
    assert refused.value.code == "confirmation_required" and refused.value.status_code == 422

    # Another conversation's redaction id is not found here.
    other = await add_meeting(db_session, project_id=project.id, number=2, author_id=admin.id, title="Other sync")
    await db_session.commit()
    with acting_principal.signed_in(admin.id), pytest.raises(AppError) as refused:
        await _review.purge_redaction(
            db_session, await conversation_of(db_session, other), redaction.id, confirmed, admin
        )
    assert refused.value.status_code == 404

    assert f"conv.passage_redactions: {SECRET}" in await _tables_holding(db_session, SECRET)
    assert await _audit_rows(db_session, project) == []


async def _edit(db: AsyncSession, meeting: Meeting, actor: User, number: int, words: str) -> None:
    conversation = await conversation_of(db, meeting)
    body = PassageEditIn(lock_version=await _lock(db, meeting, number), text=words)
    await _review.edit(db, conversation, number, body, actor)
    await db.commit()


async def test_a_purge_reaches_the_passages_split_from_it_and_nothing_else(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    _project, admin, _reviewer, meeting = world
    badge = "Tamarind 3318"
    # Passage 1, unrelated to passage 2, has its own redaction, whose kept history must survive.
    await _edit(db_session, meeting, admin, 1, f"Good morning, the badge is {badge}.")
    await _redact_words(db_session, meeting, admin, None, number=1)
    conversation = await conversation_of(db_session, meeting)
    cut = len(f"The vault code is {SECRET}")
    await _review.split(db_session, conversation, 2, PassageSplitIn(at=cut), admin)
    await db_session.commit()
    assert await _text(db_session, meeting, 4) == f"and we meet in {ROOM}."
    # The room is redacted in passage 4, which was split from passage 2: their whole history is hidden.
    redaction = await _redact_words(db_session, meeting, admin, ROOM, number=4)

    await _purge(db_session, meeting, admin, redaction)

    assert await _tables_holding(db_session, ROOM, MISHEARD) == []
    # Passage 2 still says the code (nobody redacted it); its earlier versions are gone with the purge.
    assert await _tables_holding(db_session, SECRET) == ["conv.passage_chunks: " + SECRET, "conv.passages: " + SECRET]
    assert sorted(await _tables_holding(db_session, badge)) == [
        f"conv.passage_redactions: {badge}",
        f"conv.passage_revision_originals: {badge}",
    ]


async def test_a_history_only_redaction_can_be_purged(
    db_session: AsyncSession, world: tuple[Project, User, User, Meeting]
) -> None:
    project, admin, _reviewer, meeting = world
    words = "Saffron gate 2741"
    await _edit(db_session, meeting, admin, 3, f"The side door is {words}.")
    conversation = await conversation_of(db_session, meeting)
    await _review.delete(db_session, conversation, 3, admin)
    await db_session.commit()
    redaction = await _redact_words(db_session, meeting, admin, None, number=3)
    assert redaction.text is None
    assert await _tables_holding(db_session, words) == ["conv.passage_revision_originals: " + words]

    out = await _purge(db_session, meeting, admin, redaction)

    assert out.purged_at is not None and out.history_only is True
    assert await _tables_holding(db_session, words) == []
    marker = await db_session.get(PassageRevision, (redaction.kind, redaction.revision_id), populate_existing=True)
    assert marker is not None and (marker.details or {}).get("purged") is True
    assert len(await _audit_rows(db_session, project)) == 1
