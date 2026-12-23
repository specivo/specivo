"""Transcript review against the database: each operation's stored result and its revision row.

Every operation is checked twice: the passages as stored (text, times,
speaker, number, position) and the ``passage_revisions`` row it wrote (action,
old and new values, the numbers in ``details``, who). Numbering invariants are
checked after long sequences of split, merge and delete; verify and the
automatic unverify after an edit; passages without times; Thai text; the
passage link hooks and the re-index hook.
"""

from __future__ import annotations

import json
import random
import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage, PassageRevision, Speaker
from specivo.conversations.schemas.transcript_review import PassageEditIn, PassageMergeIn, PassageSplitIn
from specivo.conversations.services import passage_hooks
from specivo.conversations.services.transcript_review import TranscriptReviewService
from specivo.conversations.services.transcript_service import TranscriptService, TranscriptUpload
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, ValidationError
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.meeting_conversation import conversation_of
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.meeting import add_meeting
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_review = TranscriptReviewService()
_import = TranscriptService()

Row = tuple[str | None, int | None, int | None, str]

ROWS: list[Row] = [
    ("Alex Kim", 0, 4_000, "Good morning."),
    ("Priya Nair", 4_000, 9_000, "Morning. The build is green."),
    ("Alex Kim", 9_000, 10_000, "Great."),
    ("Alex Kim", 10_000, 14_000, "We ship Friday. Tests first."),
    ("Priya Nair", 14_500, 18_000, "Agreed."),
    ("Somchai Jaidee", 18_000, 22_000, "น้ำแข็งเย็นมาก ขอบคุณครับ"),
]


def canonical(rows: Sequence[Row]) -> bytes:
    passages = [{"speaker": s, "start_ms": a, "end_ms": b, "text": t} for s, a, b, t in rows]
    return json.dumps({"format": "specivo_json", "version": 1, "passages": passages}).encode()


@pytest.fixture
async def world(db_session: AsyncSession) -> tuple[Project, User, Meeting]:
    project = ProjectFactory.build(key="TRV", identifier="trv")
    admin = AdminUserFactory.build(login="trv_admin", status="active")
    db_session.add_all([project, admin])
    await db_session.flush()
    db_session.add(EnabledModule(project_id=project.id, name="meetings"))
    meeting = await add_meeting(db_session, project_id=project.id, number=1, author_id=admin.id, title="Release sync")
    await db_session.commit()
    await _import.import_(
        db_session, await conversation_of(db_session, meeting), admin, TranscriptUpload(content=canonical(ROWS))
    )
    await db_session.commit()
    return project, admin, meeting


async def _stored(db: AsyncSession, meeting: Meeting) -> list[tuple[int, int, str | None, int | None, int | None, str]]:
    rows = await db.execute(
        select(Passage.number, Passage.position, Speaker.label, Passage.start_ms, Passage.end_ms, Passage.text)
        .outerjoin(Speaker, Speaker.id == Passage.speaker_id)
        .where(Passage.conversation_id == meeting.conversation_id)
        .order_by(Passage.position)
    )
    return [tuple(r) for r in rows.all()]  # type: ignore[misc]


async def _revisions(db: AsyncSession, meeting: Meeting, *actions: str) -> list[PassageRevision]:
    stmt = (
        select(PassageRevision)
        .where(PassageRevision.conversation_id == meeting.conversation_id)
        .order_by(PassageRevision.seq)
    )
    if actions:
        stmt = stmt.where(PassageRevision.action.in_(actions))
    return list((await db.execute(stmt)).scalars())


async def _lock(db: AsyncSession, meeting: Meeting, number: int) -> int:
    value = await db.scalar(
        select(Passage.lock_version).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    assert value is not None
    return int(value)


def _invariants(stored: Sequence[tuple[Any, ...]], retired: set[int]) -> None:
    numbers = [row[0] for row in stored]
    positions = [row[1] for row in stored]
    assert len(set(numbers)) == len(numbers)
    assert positions == list(range(1, len(stored) + 1))
    assert not set(numbers) & retired


# ---------------------------------------------------------------------------
# Edit
# ---------------------------------------------------------------------------


async def test_criterion_1_edit_text_stores_it_and_a_revision(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    lock = await _lock(db_session, meeting, 4)
    out = await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        4,
        PassageEditIn(lock_version=lock, text="We ship Monday."),
        admin,
    )
    assert [p.text for p in out.passages] == ["We ship Monday."]
    assert out.passages[0].lock_version == lock + 1
    assert (await _stored(db_session, meeting))[3][5] == "We ship Monday."
    (row,) = await _revisions(db_session, meeting, "edit_text")
    assert row.passage_number == 4
    assert row.old_text == "We ship Friday. Tests first." and row.new_text == "We ship Monday."
    assert row.user_id == admin.id and row.api_key_id is None and row.on_behalf_of_id is None
    assert row.autonomous is False
    assert row.details == {"numbers": [4]}


async def test_change_speaker_by_label_and_by_id_writes_change_speaker(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    priya = await db_session.scalar(
        select(Speaker.id).where(Speaker.conversation_id == meeting.conversation_id, Speaker.label == "Priya Nair")
    )
    lock = await _lock(db_session, meeting, 3)
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        3,
        PassageEditIn(lock_version=lock, speaker_id=priya),
        admin,
    )
    lock = await _lock(db_session, meeting, 5)
    out = await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        5,
        PassageEditIn(lock_version=lock, speaker="Mali Chai"),
        admin,
    )
    assert out.passages[0].speaker == "Mali Chai"
    stored = await _stored(db_session, meeting)
    assert stored[2][2] == "Priya Nair" and stored[4][2] == "Mali Chai"
    first, second = await _revisions(db_session, meeting, "change_speaker")
    assert first.passage_number == 3 and first.new_speaker_id == priya
    assert first.details == {"numbers": [3], "old_speaker": "Alex Kim", "new_speaker": "Priya Nair"}
    assert second.details == {"numbers": [5], "old_speaker": "Priya Nair", "new_speaker": "Mali Chai"}
    # Clearing the speaker.
    lock = await _lock(db_session, meeting, 5)
    out = await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        5,
        PassageEditIn(lock_version=lock, speaker_id=None),
        admin,
    )
    assert out.passages[0].speaker is None


async def test_text_and_speaker_in_one_edit_write_two_rows_and_no_change_writes_none(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    lock = await _lock(db_session, meeting, 1)
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        1,
        PassageEditIn(lock_version=lock, text="Hello.", speaker="Mali"),
        admin,
    )
    assert await _lock(db_session, meeting, 1) == lock + 1  # one versioned update for both fields
    assert [r.action for r in await _revisions(db_session, meeting, "edit_text", "change_speaker")] == [
        "edit_text",
        "change_speaker",
    ]
    lock = await _lock(db_session, meeting, 1)
    await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        1,
        PassageEditIn(lock_version=lock, text="Hello."),
        admin,
    )
    assert len(await _revisions(db_session, meeting, "edit_text")) == 1
    assert await _lock(db_session, meeting, 1) == lock


async def test_edit_refusals(db_session: AsyncSession, world: tuple[Project, User, Meeting]) -> None:
    _project, admin, meeting = world
    lock = await _lock(db_session, meeting, 2)
    with pytest.raises(ConflictError):
        await _review.edit(
            db_session,
            await conversation_of(db_session, meeting),
            2,
            PassageEditIn(lock_version=lock - 1, text="Stale."),
            admin,
        )
    with pytest.raises(NotFoundError):
        await _review.edit(
            db_session,
            await conversation_of(db_session, meeting),
            99,
            PassageEditIn(lock_version=1, text="Nothing."),
            admin,
        )
    with pytest.raises(ValidationError):
        await _review.edit(
            db_session,
            await conversation_of(db_session, meeting),
            2,
            PassageEditIn(lock_version=lock, speaker_id=999_999),
            admin,
        )
    assert await _revisions(db_session, meeting, "edit_text", "change_speaker") == []


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


async def test_criterion_2_split_at_the_sentence_boundary(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    before = await _stored(db_session, meeting)
    out = await _review.split(db_session, await conversation_of(db_session, meeting), 4, PassageSplitIn(at=15), admin)
    stored = await _stored(db_session, meeting)
    first, second = stored[3], stored[4]
    assert first[0] == 4 and first[5] == "We ship Friday." and first[2] == "Alex Kim"
    assert second[0] == 7 and second[5] == "Tests first." and second[2] == "Alex Kim"
    assert first[3] == 10_000 and second[4] == 14_000
    assert first[4] == second[3] and 10_000 < first[4] < 14_000
    # Later passages keep their numbers and move one position.
    assert [(n, p) for n, p, *_ in stored[5:]] == [(n, p + 1) for n, p, *_ in before[4:]]
    _invariants(stored, set())
    assert [p.number for p in out.passages] == [4, 7]
    (row,) = await _revisions(db_session, meeting, "split")
    assert row.passage_number == 4
    assert row.old_text == "We ship Friday. Tests first." and row.new_text == "We ship Friday."
    assert row.details is not None
    assert row.details["numbers"] == [4, 7] and row.details["new_number"] == 7
    assert row.details["second_text"] == "Tests first." and row.details["at"] == 15
    assert row.details["at_ms"] == first[4] and row.details["old_times"] == [10_000, 14_000]
    assert row.user_id == admin.id
    assert (await conversation_of(db_session, meeting)).passage_sequence == 7


async def test_split_with_a_given_time_and_bad_points(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    await _review.split(
        db_session, await conversation_of(db_session, meeting), 2, PassageSplitIn(at=8, at_ms=5_000), admin
    )
    stored = await _stored(db_session, meeting)
    assert stored[1][3:] == (4_000, 5_000, "Morning.") and stored[2][3:] == (5_000, 9_000, "The build is green.")
    for data in (PassageSplitIn(at=6, at_ms=1_000), PassageSplitIn(at=6, at_ms=99_000)):
        with pytest.raises(AppError) as err:
            await _review.split(db_session, await conversation_of(db_session, meeting), 3, data, admin)
        assert err.value.code == "bad_split_point"
    with pytest.raises(AppError) as err:
        await _review.split(
            db_session, await conversation_of(db_session, meeting), 3, PassageSplitIn(at=6), admin
        )  # "Great." has 6 code points
    assert err.value.code == "bad_split_point"
    assert len(await _revisions(db_session, meeting, "split")) == 1


async def test_split_thai_text_inside_a_combining_sequence_moves_to_a_boundary(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    # Passage 6 starts "น้ำ": offset 1 or 2 would cut the marks off the consonant.
    await _review.split(db_session, await conversation_of(db_session, meeting), 6, PassageSplitIn(at=2), admin)
    stored = await _stored(db_session, meeting)
    assert stored[5][5] == "น้ำ" and stored[6][5] == "แข็งเย็นมาก ขอบคุณครับ"
    (row,) = await _revisions(db_session, meeting, "split")
    assert row.details is not None and row.details["at"] == 3 and row.details["requested_at"] == 2


async def test_split_and_merge_passages_without_times(db_session: AsyncSession, world: Any) -> None:
    _project, admin, meeting = world
    await _import.import_(
        db_session,
        await conversation_of(db_session, meeting),
        admin,
        TranscriptUpload(
            content=canonical([("Alex", None, None, "One two. Three four."), ("Alex", None, None, "Five.")])
        ),
    )
    await db_session.commit()
    first = (await _stored(db_session, meeting))[0][0]
    await _review.split(db_session, await conversation_of(db_session, meeting), first, PassageSplitIn(at=8), admin)
    stored = await _stored(db_session, meeting)
    assert [(s, e, t) for _n, _p, _l, s, e, t in stored] == [
        (None, None, "One two."),
        (None, None, "Three four."),
        (None, None, "Five."),
    ]
    await _review.merge(db_session, await conversation_of(db_session, meeting), stored[1][0], PassageMergeIn(), admin)
    stored = await _stored(db_session, meeting)
    assert [(s, e, t) for _n, _p, _l, s, e, t in stored] == [
        (None, None, "One two."),
        (None, None, "Three four. Five."),
    ]


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


async def test_criterion_3_merge_joins_with_a_space_and_takes_both_ends(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    out = await _review.merge(db_session, await conversation_of(db_session, meeting), 3, PassageMergeIn(), admin)
    stored = await _stored(db_session, meeting)
    assert stored[2] == (3, 3, "Alex Kim", 9_000, 14_000, "Great. We ship Friday. Tests first.")
    assert [n for n, *_ in stored] == [1, 2, 3, 5, 6]
    _invariants(stored, {4})
    assert out.removed_numbers == [4]
    (row,) = await _revisions(db_session, meeting, "merge")
    assert row.passage_number == 3 and row.old_text == "Great."
    assert row.new_text == "Great. We ship Friday. Tests first."
    assert row.details is not None and row.details["numbers"] == [3, 4]
    assert row.details["merged_text"] == "We ship Friday. Tests first." and row.details["forced"] is False


async def test_merge_of_different_speakers_needs_force(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    with pytest.raises(AppError) as err:
        await _review.merge(db_session, await conversation_of(db_session, meeting), 1, PassageMergeIn(), admin)
    assert err.value.code == "different_speakers" and err.value.status_code == 422
    assert await _revisions(db_session, meeting, "merge") == []
    await _review.merge(db_session, await conversation_of(db_session, meeting), 1, PassageMergeIn(force=True), admin)
    stored = await _stored(db_session, meeting)
    assert stored[0][2] == "Alex Kim" and stored[0][5] == "Good morning. Morning. The build is green."
    (row,) = await _revisions(db_session, meeting, "merge")
    assert row.details is not None and row.details["forced"] is True and row.details["merged_speaker"] == "Priya Nair"


async def test_merge_of_the_last_passage_is_refused(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    with pytest.raises(AppError) as err:
        await _review.merge(
            db_session, await conversation_of(db_session, meeting), 6, PassageMergeIn(force=True), admin
        )
    assert err.value.code == "no_next_passage"


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


async def test_delete_closes_up_positions_and_records_the_passage(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    await _review.delete(db_session, await conversation_of(db_session, meeting), 2, admin)
    stored = await _stored(db_session, meeting)
    assert [n for n, *_ in stored] == [1, 3, 4, 5, 6]
    _invariants(stored, {2})
    (row,) = await _revisions(db_session, meeting, "delete")
    assert row.passage_number == 2 and row.old_text == "Morning. The build is green." and row.new_text is None
    assert row.old_speaker_id is not None
    assert row.details == {"numbers": [2], "position": 2, "old_speaker": "Priya Nair", "old_times": [4_000, 9_000]}


# ---------------------------------------------------------------------------
# Invariants after many operations
# ---------------------------------------------------------------------------


async def test_numbering_invariants_after_a_random_sequence(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    rng = random.Random(704)
    retired: set[int] = set()
    seen: set[int] = {n for n, *_ in await _stored(db_session, meeting)}
    for _step in range(40):
        stored = await _stored(db_session, meeting)
        number, _pos, _label, _s, _e, text = rng.choice(stored)
        op = rng.choice(["split", "merge", "delete"] if len(stored) > 2 else ["split"])
        try:
            if op == "split" and len(text) > 1:
                await _review.split(
                    db_session,
                    await conversation_of(db_session, meeting),
                    number,
                    PassageSplitIn(at=rng.randint(1, len(text) - 1)),
                    admin,
                )
            elif op == "merge":
                out = await _review.merge(
                    db_session, await conversation_of(db_session, meeting), number, PassageMergeIn(force=True), admin
                )
                retired.update(out.removed_numbers)
            elif op == "delete":
                await _review.delete(db_session, await conversation_of(db_session, meeting), number, admin)
                retired.add(number)
        except AppError as exc:
            assert exc.code in {"bad_split_point", "no_next_passage"}
        stored = await _stored(db_session, meeting)
        _invariants(stored, retired)
        numbers = {n for n, *_ in stored}
        new = numbers - seen
        assert all(n > max(seen) for n in new)  # a new number is always fresh
        seen |= numbers
    revisions = await _revisions(db_session, meeting, "split", "merge", "delete")
    assert revisions and all(r.details and r.details["numbers"] for r in revisions)


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


async def test_criterion_4_verify_then_an_edit_unverifies(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    project, admin, meeting = world
    status = await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    assert status.transcript_status == "verified"
    assert status.verified_by is not None and status.verified_by.id == admin.id and status.verified_at is not None
    assert meeting.verified_by_id == admin.id
    again = await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    assert again.verified_at == status.verified_at
    assert len(await _revisions(db_session, meeting, "verify")) == 1

    lock = await _lock(db_session, meeting, 1)
    out = await _review.edit(
        db_session,
        await conversation_of(db_session, meeting),
        1,
        PassageEditIn(lock_version=lock, text="Hello all."),
        admin,
    )
    assert out.transcript_status == "imported"
    await db_session.refresh(meeting)
    assert meeting.transcript_status == "imported" and meeting.verified_by_id is None and meeting.verified_at is None
    rows = await _revisions(db_session, meeting, "verify", "edit_text", "unverify")
    assert [r.action for r in rows] == ["verify", "edit_text", "unverify"]
    assert rows[2].details == {"reason": "edited", "after": "edit_text"} and rows[2].user_id == admin.id
    events = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog.event_type, SecurityAuditLog.details)
                    .where(SecurityAuditLog.project_id == project.id)
                    .where(SecurityAuditLog.event_type.like("meeting_transcript_%verified"))
                    .order_by(SecurityAuditLog.id)
                )
            )
        ).all()
    )
    assert [e for e, _d in events] == ["meeting_transcript_verified", "meeting_transcript_unverified"]
    assert events[1][1]["reason"] == "edited" and events[1][1]["number"] == meeting.number
    assert "Hello" not in str(events)


@pytest.mark.parametrize("operation", ["split", "merge", "delete", "speaker"])
async def test_every_change_unverifies(
    db_session: AsyncSession, world: tuple[Project, User, Meeting], operation: str
) -> None:
    _project, admin, meeting = world
    await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    if operation == "split":
        await _review.split(db_session, await conversation_of(db_session, meeting), 4, PassageSplitIn(at=15), admin)
    elif operation == "merge":
        await _review.merge(db_session, await conversation_of(db_session, meeting), 3, PassageMergeIn(), admin)
    elif operation == "delete":
        await _review.delete(db_session, await conversation_of(db_session, meeting), 3, admin)
    else:
        lock = await _lock(db_session, meeting, 3)
        await _review.edit(
            db_session,
            await conversation_of(db_session, meeting),
            3,
            PassageEditIn(lock_version=lock, speaker="Mali"),
            admin,
        )
    assert meeting.transcript_status == "imported"
    (row,) = await _revisions(db_session, meeting, "unverify")
    assert row.details is not None and row.details["reason"] == "edited"


async def test_unverify_by_request_and_verify_without_a_transcript(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    project, admin, meeting = world
    assert (
        await _review.unverify(db_session, await conversation_of(db_session, meeting), admin)
    ).transcript_status == "imported"
    assert await _revisions(db_session, meeting, "unverify") == []
    await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    status = await _review.unverify(db_session, await conversation_of(db_session, meeting), admin)
    assert status.transcript_status == "imported" and status.verified_by is None
    (row,) = await _revisions(db_session, meeting, "unverify")
    assert row.details == {"reason": "request"} and row.passage_number is None

    empty = await add_meeting(db_session, project_id=project.id, number=2, author_id=admin.id, title="Empty")
    await db_session.commit()
    with pytest.raises(AppError) as err:
        await _review.verify(db_session, await conversation_of(db_session, empty), admin)
    assert err.value.code == "no_transcript"


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


class _RecordingLinks:
    """Stands in for the passage link feature: passages in ``linked`` have links."""

    def __init__(self) -> None:
        self.linked: set[int] = set()
        self.calls: list[tuple[Any, ...]] = []

    async def has_links(self, session: AsyncSession, passage_id: int) -> bool:
        return passage_id in self.linked

    async def on_split(
        self, session: AsyncSession, passage_id: int, new_passage_id: int, cut: int, second_offset: int
    ) -> None:
        self.calls.append(("split", passage_id, new_passage_id, cut, second_offset))

    async def on_merge(self, session: AsyncSession, first_id: int, second_id: int, shift: int) -> None:
        # The second passage still exists when the hook runs, so its links can be moved.
        assert await session.get(Passage, ("meeting", second_id)) is not None
        self.calls.append(("merge", first_id, second_id, shift))

    async def on_redact(self, session: AsyncSession, passage_id: int, start: int, end: int, length: int) -> None:
        self.calls.append(("redact", passage_id, start, end, length))

    async def on_edit(self, session: AsyncSession, passage_id: Any, old_text: str, new_text: str) -> None:
        # Called once the new text is stored, with both texts.
        stored = await session.scalar(select(Passage.text).where(Passage.id == passage_id))
        assert stored == new_text
        self.calls.append(("edit", passage_id, old_text, new_text))

    async def on_delete(self, session: AsyncSession, passage_ids: Sequence[Any], actor: User) -> None:
        self.calls.append(("delete", list(passage_ids)))

    async def on_clear(self, session: AsyncSession, conversation_id: int, actor: User) -> None:
        self.calls.append(("clear", conversation_id))


async def _id(db: AsyncSession, meeting: Meeting, number: int) -> uuid.UUID:
    value = await db.scalar(
        select(Passage.id).where(Passage.conversation_id == meeting.conversation_id, Passage.number == number)
    )
    assert value is not None
    return value


async def test_link_hooks_follow_split_merge_and_block_delete(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    links = _RecordingLinks()
    reindexed: list[tuple[int, list[int], list[int]]] = []

    async def reindex(
        _session: AsyncSession, meeting_id: int, changed: Sequence[int], removed: Sequence[int], _actor: object
    ) -> None:
        reindexed.append((meeting_id, list(changed), list(removed)))

    passage_hooks.register_link_hooks(links)
    passage_hooks.register_reindex(reindex)
    try:
        four = await _id(db_session, meeting, 4)
        conversation = await conversation_of(db_session, meeting)
        lock = await _lock(db_session, meeting, 4)
        await _review.edit(db_session, conversation, 4, PassageEditIn(lock_version=lock, speaker="Priya Nair"), admin)
        assert links.calls == []  # a speaker change does not touch the text
        lock = await _lock(db_session, meeting, 4)
        await _review.edit(
            db_session, conversation, 4, PassageEditIn(lock_version=lock, text="We ship Friday. Tests first!"), admin
        )
        assert links.calls == [("edit", four, "We ship Friday. Tests first.", "We ship Friday. Tests first!")]
        lock = await _lock(db_session, meeting, 4)
        await _review.edit(
            db_session, conversation, 4, PassageEditIn(lock_version=lock, text="We ship Friday. Tests first."), admin
        )
        links.calls.clear()
        await _review.split(db_session, await conversation_of(db_session, meeting), 4, PassageSplitIn(at=15), admin)
        seven = await _id(db_session, meeting, 7)
        assert links.calls[-1] == ("split", four, seven, 15, 16)
        assert reindexed[-1] == (meeting.conversation_id, [four, seven], [])

        await _review.merge(db_session, await conversation_of(db_session, meeting), 4, PassageMergeIn(), admin)
        # The second passage's links move first; then what still points at it goes with it (no foreign key).
        assert links.calls[-2:] == [("merge", four, seven, len("We ship Friday.") + 1), ("delete", [seven])]
        assert reindexed[-1] == (meeting.conversation_id, [four], [seven])

        links.linked.add(four)
        with pytest.raises(AppError) as err:
            await _review.delete(db_session, await conversation_of(db_session, meeting), 4, admin)
        assert err.value.code == "passage_has_links" and err.value.status_code == 409
        assert await _revisions(db_session, meeting, "delete") == []
        assert await _id(db_session, meeting, 4) == four
    finally:
        passage_hooks.unregister_link_hooks(links)
        passage_hooks.unregister_reindex(reindex)


async def test_split_merge_and_delete_with_a_stale_lock_version_are_conflicts(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    stale = await _lock(db_session, meeting, 4) - 1
    with pytest.raises(ConflictError):
        await _review.split(
            db_session, await conversation_of(db_session, meeting), 4, PassageSplitIn(at=15, lock_version=stale), admin
        )
    with pytest.raises(ConflictError):
        await _review.merge(
            db_session, await conversation_of(db_session, meeting), 3, PassageMergeIn(lock_version=stale), admin
        )
    with pytest.raises(ConflictError):
        await _review.delete(db_session, await conversation_of(db_session, meeting), 4, admin, lock_version=stale)
    assert await _revisions(db_session, meeting, "split", "merge", "delete") == []
    assert len(await _stored(db_session, meeting)) == len(ROWS)


async def test_an_import_over_a_verified_transcript_writes_unverify(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    project, admin, meeting = world
    await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    await _import.import_(
        db_session,
        await conversation_of(db_session, meeting),
        admin,
        TranscriptUpload(content=canonical([("Alex Kim", 30_000, 31_000, "Bye.")]), mode="append"),
    )
    assert meeting.transcript_status == "imported" and meeting.verified_by_id is None
    rows = await _revisions(db_session, meeting)
    assert [r.action for r in rows][-3:] == ["verify", "import", "unverify"]
    assert rows[-1].details == {"reason": "edited", "after": "import"}
    events = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog.event_type).where(
                        SecurityAuditLog.project_id == project.id,
                        SecurityAuditLog.event_type == "meeting_transcript_unverified",
                    )
                )
            )
        ).scalars()
    )
    assert events == ["meeting_transcript_unverified"]


async def test_verify_a_transcript_whose_passages_were_all_deleted_is_refused(
    db_session: AsyncSession, world: tuple[Project, User, Meeting]
) -> None:
    _project, admin, meeting = world
    for number in range(1, len(ROWS) + 1):
        await _review.delete(db_session, await conversation_of(db_session, meeting), number, admin)
    with pytest.raises(AppError) as err:
        await _review.verify(db_session, await conversation_of(db_session, meeting), admin)
    assert err.value.code == "no_transcript"
