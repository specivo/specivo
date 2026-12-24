"""Transcript redaction against the database: what is stored where, Thai spans, later edits, hooks and status.

The storage rule is checked on the raw tables: after a redaction the hidden
text is in ``passage_redactions`` and ``passage_revision_originals`` only,
never in ``passages`` or ``passage_revisions``, also after the passage is
split and merged again.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.conversations.schemas.transcript_review import (
    PassageEditIn,
    PassageMergeIn,
    PassageRedactIn,
    PassageSplitIn,
)
from specivo.conversations.services import passage_hooks, transcript_redaction
from specivo.conversations.services.passage_revisions import RevisionReader
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.core.exceptions import AppError
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.meeting_conversation import conversation_of
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_review = TranscriptReviewService()
_import = TranscriptService()

SECRET = "4417"
THAI = "รหัสคือ น้ำแข็ง ขอบคุณครับ"
ROWS = [
    ("Alex Kim", 0, 4_000, "Good morning."),
    ("Priya Nair", 4_000, 9_000, f"The vault code is {SECRET}. Keep it safe."),
    ("Somchai Jaidee", 9_000, 14_000, THAI),
    ("Alex Kim", 14_000, 18_000, "We ship Friday."),
]


def _canonical() -> bytes:
    passages = [{"speaker": s, "start_ms": a, "end_ms": b, "text": t} for s, a, b, t in ROWS]
    return json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()


@pytest.fixture
async def world(db_session: AsyncSession) -> tuple[Project, User, Meeting]:
    project = ProjectFactory.build(key="TRD", identifier="trd")
    admin = AdminUserFactory.build(login="trd_admin", status="active")
    db_session.add_all([project, admin])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    meeting = await add_meeting(db_session, project_id=project.id, number=1, author_id=admin.id, title="Vault sync")
    await db_session.commit()
    await _import.import_(
        db_session, await conversation_of(db_session, meeting), admin, TranscriptUpload(content=_canonical())
    )
    await db_session.commit()
    return project, admin, meeting


async def _text(db: AsyncSession, meeting: Meeting, number: int) -> str:
    value = await db.scalar(
        select(Passage.text).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    assert value is not None
    return str(value)


async def _redact(db: AsyncSession, meeting: Meeting, number: int, actor: User, **body: Any) -> None:
    if "start" in body:
        lock = await db.scalar(
            select(Passage.lock_version).where(
                Passage.conversation_id == meeting.conversation_id, Passage.number == number
            )
        )
        body.setdefault("lock_version", lock)
    with acting_principal.signed_in(actor.id):
        await _review.redact(db, await conversation_of(db, meeting), number, PassageRedactIn(**body), actor)


async def _visible_tables(db: AsyncSession, meeting: Meeting) -> str:
    """Everything ``passages`` and ``passage_revisions`` hold for the meeting, as one string."""
    passages = (
        (await db.execute(select(Passage.text).where(Passage.conversation_id == meeting.conversation_id)))
        .scalars()
        .all()
    )
    revisions = (
        await db.execute(
            select(PassageRevision.old_text, PassageRevision.new_text, PassageRevision.details).where(
                PassageRevision.conversation_id == meeting.conversation_id
            )
        )
    ).all()
    return json.dumps([list(passages), [list(r) for r in revisions]], ensure_ascii=False)


async def test_storage_holds_the_placeholder_and_the_hidden_text_only_in_its_own_tables(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    lock = int(
        await db_session.scalar(
            select(Passage.lock_version).where(Passage.number == 2, Passage.conversation_id == meeting.conversation_id)
        )
        or 0
    )
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        2,
        PassageEditIn(lock_version=lock, text=f"Code {SECRET}. Keep it safe."),
        admin,
    )
    start = len("Code ")
    await _redact(db_session, meeting, 2, admin, start=start, end=start + len(SECRET))
    assert await _text(db_session, meeting, 2) == "Code [redacted]. Keep it safe."
    # Later edits move the placeholder about; the text never comes back.
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 2, PassageSplitIn(at=len("Code")), admin
    )
    await _review.merge(db_session, await conversation_of(db_session, meeting), 2, PassageMergeIn(), admin)
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 2, PassageSplitIn(at=len("Code [redacted].") + 1), admin
    )
    await _review.merge(db_session, await conversation_of(db_session, meeting), 2, PassageMergeIn(), admin)
    assert await _text(db_session, meeting, 2) == "Code [redacted]. Keep it safe."
    assert SECRET not in await _visible_tables(db_session, meeting)

    (redaction,) = (await db_session.execute(select(PassageRedaction))).scalars().all()
    assert (redaction.text, redaction.start, redaction.end) == (SECRET, start, start + len(SECRET))
    originals = (await db_session.execute(select(PassageRevisionOriginal))).scalars().all()
    assert [o.old_text for o in originals] == [f"The vault code is {SECRET}. Keep it safe."]
    assert originals[0].new_text == f"Code {SECRET}. Keep it safe."


async def test_a_second_redaction_keeps_the_first_originals_and_counts_only_new_rows(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 2, PassageSplitIn(at=len("The vault code is ")), admin
    )
    await _redact(db_session, meeting, 5, admin, start=0, end=len(SECRET))
    await _review.merge(db_session, await conversation_of(db_session, meeting), 2, PassageMergeIn(), admin)
    await _redact(db_session, meeting, 2, admin)
    rows = (
        (
            await db_session.execute(
                select(PassageRevision)
                .where(PassageRevision.conversation_id == meeting.conversation_id, PassageRevision.action == "redact")
                .order_by(PassageRevision.seq)
            )
        )
        .scalars()
        .all()
    )
    assert [r.details["hidden_revisions"] for r in rows] == [1, 1]  # the split, then the merge
    assert await _text(db_session, meeting, 2) == "[redacted]"
    originals = (
        (
            await db_session.execute(
                # In the order of the history: revision ids are UUID v7 from the passage's time, not the change's.
                select(PassageRevisionOriginal)
                .join(PassageRevision, PassageRevision.id == PassageRevisionOriginal.revision_id)
                .order_by(PassageRevision.seq)
            )
        )
        .scalars()
        .all()
    )
    assert originals[0].old_text == f"The vault code is {SECRET}. Keep it safe."
    assert originals[0].details["second_text"] == f"{SECRET}. Keep it safe."
    assert originals[1].details["merged_text"] == "[redacted]. Keep it safe."
    assert SECRET not in await _visible_tables(db_session, meeting)


async def test_thai_spans_widen_to_whole_characters(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    word = "น้ำแข็ง"
    at = THAI.index(word)
    # From between the first consonant and its marks to between "ข" and its mark: both ends move outward.
    await _redact(db_session, meeting, 3, admin, start=at + 1, end=at + 5)
    assert await _text(db_session, meeting, 3) == "รหัสคือ [redacted]ง ขอบคุณครับ"
    (redaction,) = (await db_session.execute(select(PassageRedaction))).scalars().all()
    assert redaction.text == word[:6] and (redaction.start, redaction.end) == (at, at + 6)


async def test_redaction_keeps_a_verified_transcript_verified_and_calls_the_hooks(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    calls: list[tuple[Any, ...]] = []

    class Links:
        async def has_links(self, session: AsyncSession, passage_id: int) -> bool:
            return False

        async def on_split(
            self, session: AsyncSession, passage_id: int, new_passage_id: int, cut: int, second_offset: int
        ) -> None: ...

        async def on_merge(self, session: AsyncSession, first_id: int, second_id: int, shift: int) -> None: ...

        async def on_redact(self, session: AsyncSession, passage_id: int, start: int, end: int, length: int) -> None:
            calls.append(("redact", passage_id, start, end, length))

    async def reindex(
        session: AsyncSession, meeting_id: int, changed: Sequence[int], removed: Sequence[int], *_rest: object
    ) -> None:
        # The index re-reads the passage: by now it holds only the placeholder.
        texts = (await session.execute(select(Passage.text).where(Passage.id.in_(changed)))).scalars().all()
        calls.append(("reindex", meeting_id, list(changed), list(removed), list(texts)))

    links = Links()
    passage_hooks.register_link_hooks(links)
    passage_hooks.register_reindex(reindex)
    try:
        await _redact(db_session, meeting, 2, admin, start=18, end=22)
    finally:
        passage_hooks.unregister_link_hooks(links)
        passage_hooks.unregister_reindex(reindex)
    passage_id = await db_session.scalar(
        select(Passage.id).where(Passage.conversation_id == meeting.conversation_id, Passage.number == 2)
    )
    assert calls == [
        ("redact", passage_id, 18, 22, len("[redacted]")),
        ("reindex", meeting.conversation_id, [passage_id], [], ["The vault code is [redacted]. Keep it safe."]),
    ]
    assert meeting.transcript_status == "verified"


async def test_only_a_signed_in_admin_reads_the_originals(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 2, PassageSplitIn(at=len("The vault code is ")), admin
    )
    await _redact(db_session, meeting, 2, admin)
    reader = RevisionReader()
    # No signed-in mark: a task, a key or code outside a request is not privileged, even as an administrator.
    items, _total = await reader.list_for_reader(db_session, await conversation_of(db_session, meeting), admin)
    assert SECRET not in json.dumps([i.model_dump(mode="json") for i in items])
    with acting_principal.signed_in(admin.id):
        items, _total = await reader.list_for_reader(db_session, await conversation_of(db_session, meeting), admin)
        assert any(i.old_text and SECRET in i.old_text for i in items)
        assert await transcript_redaction.can_see_redacted(db_session, admin, meeting.project_id)


async def test_redact_without_a_signed_in_person_is_refused(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    with pytest.raises(AppError) as err:
        await _review.redact(db_session, await conversation_of(db_session, meeting), 2, PassageRedactIn(), admin)
    assert err.value.code == "api_key_not_allowed" and err.value.status_code == 403
    assert SECRET in await _text(db_session, meeting, 2)


async def test_a_repeat_writes_nothing(db_session: AsyncSession, world: tuple[Project, User, Meeting]) -> None:
    _project, admin, meeting = world
    await _redact(db_session, meeting, 2, admin)
    await _redact(db_session, meeting, 2, admin)
    count = len((await db_session.execute(select(PassageRedaction))).scalars().all())
    assert count == 1
    actions = (
        (
            await db_session.execute(
                select(PassageRevision.action).where(PassageRevision.conversation_id == meeting.conversation_id)
            )
        )
        .scalars()
        .all()
    )
    assert list(actions).count("redact") == 1


async def test_the_lineage_reaches_through_several_splits_and_merges(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    lock = int(
        await db_session.scalar(
            select(Passage.lock_version).where(Passage.number == 1, Passage.conversation_id == meeting.conversation_id)
        )
        or 0
    )
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        1,
        PassageEditIn(lock_version=lock, text=f"Morning, {SECRET}."),
        admin,
    )
    # 1 is merged with 2; the result is split (making 5); 5 is merged with 3, and 5 is redacted.
    await _review.merge(db_session, await conversation_of(db_session, meeting), 1, PassageMergeIn(force=True), admin)
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 1, PassageSplitIn(at=len(f"Morning, {SECRET}.")), admin
    )
    await _review.merge(db_session, await conversation_of(db_session, meeting), 5, PassageMergeIn(force=True), admin)
    await _redact(db_session, meeting, 5, admin)
    edit = await db_session.scalar(
        select(PassageRevision).where(
            PassageRevision.conversation_id == meeting.conversation_id, PassageRevision.action == "edit_text"
        )
    )
    assert edit is not None and edit.old_text == edit.new_text == "[redacted]"


async def test_a_span_that_would_grow_the_passage_past_the_limit_is_refused(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS

    _project, admin, meeting = world
    lock = int(
        await db_session.scalar(
            select(Passage.lock_version).where(Passage.number == 4, Passage.conversation_id == meeting.conversation_id)
        )
        or 0
    )
    long_text = "a" * TRANSCRIPT_MAX_PASSAGE_CHARS
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        4,
        PassageEditIn(lock_version=lock, text=long_text),
        admin,
    )
    with pytest.raises(AppError) as err:
        await _redact(db_session, meeting, 4, admin, start=0, end=2)
    assert err.value.code == "passage_too_long"
