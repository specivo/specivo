"""Undoing a redaction: the paths the first undo tests covered by reasoning only.

- A history row handed to a redaction of another month moves into that month
  with its original, so no row points across months.
- A split or a merge between the redaction and the undo.
- The passage text length limit when the hidden words go back.
- The count of restored rows when a purge had emptied an original already, and
  the audit event's id of the ``unredact`` row after a later redaction moved it.
- The search hook after an undo (links are in ``test_passage_link_redaction_undo``).

The month world starts a meeting two minutes before a month ends, so the
passages after the cut of a split land in the next month.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import month_of
from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.conversations.schemas.transcript_review import PassageMergeIn, PassageSplitIn
from specivo.conversations.services import passage_hooks
from specivo.core.constants import TRANSCRIPT_MAX_PASSAGE_CHARS
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.meeting_conversation import conversation_of
from tests.services.test_transcript_redaction_undo import (
    FIXED,
    MISHEARD,
    ROOM,
    SECRET,
    _dumped,
    _edit,
    _edit_row,
    _history,
    _holding,
    _purge,
    _redact,
    _redactions,
    _review,
    _text,
    _undo,
    _undo_events,
    _unredact_row,
    build_world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

World = tuple[Project, User, User, User, Meeting]

#: Two minutes before the end of a month: passage 2 (4 s in) is in November, a cut 150 s in is in December.
STARTS_AT = datetime(2026, 11, 30, 23, 58, tzinfo=UTC)
LONG_ROWS = [
    ("Alex Kim", 0, 4_000, "Good morning."),
    ("Priya Nair", 4_000, 400_000, f"The vault code is {MISHEARD} and we meet in {ROOM}."),
    ("Somchai Jaidee", 400_000, 410_000, "We ship on Friday."),
]
CUT_MS = 150_000


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    """The world of the undo tests: passage 2 said the secret, misheard then corrected."""
    return await build_world(db_session)


@pytest.fixture
async def month_world(db_session: AsyncSession) -> World:
    return await build_world(db_session, LONG_ROWS, starts_at=STARTS_AT)


async def _split(
    db: AsyncSession, meeting: Meeting, actor: User, number: int, at: int, at_ms: int | None = None
) -> None:
    with acting_principal.signed_in(actor.id):
        await _review.split(db, await conversation_of(db, meeting), number, PassageSplitIn(at=at, at_ms=at_ms), actor)
    await db.commit()


async def _merge(db: AsyncSession, meeting: Meeting, actor: User, number: int) -> None:
    body = PassageMergeIn(force=True)
    with acting_principal.signed_in(actor.id):
        await _review.merge(db, await conversation_of(db, meeting), number, body, actor)
    await db.commit()


async def _across_months(db: AsyncSession, meeting: Meeting) -> list[tuple[str, str]]:
    """The originals whose revision is in another month than the redaction that owns them: ``(revision, redaction)``."""
    rows = await db.execute(
        select(PassageRevisionOriginal.revision_id, PassageRedaction.revision_id)
        .join(PassageRedaction, PassageRedaction.id == PassageRevisionOriginal.redaction_id)
        .where(PassageRevisionOriginal.conversation_id == meeting.conversation_id)
    )
    return [(str(a), str(b)) for a, b in rows.all() if month_of(a) != month_of(b)]


async def _owned_by(db: AsyncSession, redaction: PassageRedaction) -> list[PassageRevision]:
    """The history rows whose kept original *redaction* owns, oldest first."""
    rows = await db.scalars(
        select(PassageRevision)
        .join(PassageRevisionOriginal, PassageRevisionOriginal.revision_id == PassageRevision.id)
        .where(PassageRevisionOriginal.redaction_id == redaction.id)
        .order_by(PassageRevision.seq)
        .execution_options(populate_existing=True)
    )
    return list(rows)


# ----------------------------------------------------------------------
# Cross-month hand-over
# ----------------------------------------------------------------------


async def _split_world(db: AsyncSession, world: World) -> tuple[PassageRedaction, PassageRedaction]:
    """Passage 2 (November) split, its second part 4 (December); a redaction in each; returns both."""
    _project, admin, _reviewer, _manager, meeting = world
    await _split(db, meeting, admin, 2, FIXED.index("we meet"), CUT_MS)
    first = await _redact(db, meeting, admin, SECRET, 2)
    second = await _redact(db, meeting, admin, ROOM, 4)
    assert month_of(first.revision_id) != month_of(second.revision_id)
    return first, second


async def test_history_rows_handed_to_a_redaction_of_another_month_move_with_their_originals(
    db_session: AsyncSession, month_world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = month_world
    first, second = await _split_world(db_session, month_world)
    hidden = await _owned_by(db_session, first)
    assert {row.action for row in hidden} == {"edit_text", "split"}
    assert {month_of(row.id) for row in hidden} == {month_of(first.revision_id)}
    order = [(r.action, r.passage_number) for r in await _history(db_session, meeting, admin)]

    out = await _undo(db_session, meeting, admin, first)

    # The second redaction covers both rows (it came later, its lineage joins 2 and 4): they stay hidden under it.
    assert (out.span_placed, out.restored_revisions, out.kept_revisions) == (True, 0, len(hidden))
    moved = await _owned_by(db_session, second)
    assert [row.seq for row in moved] == [row.seq for row in hidden]
    assert {month_of(row.id) for row in moved} == {month_of(second.revision_id)}
    assert await _across_months(db_session, meeting) == []
    assert [(r.action, r.passage_number) for r in await _history(db_session, meeting, admin)][: len(order)] == order
    # Nobody but an administrator reads them.
    assert SECRET not in await _dumped(db_session, meeting, reviewer)
    assert (await _edit_row(db_session, meeting, admin)).old_text == LONG_ROWS[1][3]
    assert (await _edit_row(db_session, meeting, reviewer)).redacted is True
    assert await _text(db_session, meeting, 2) == "The vault code is Juniper 7741 and"

    # Undoing the keeper gives the rows their text, and nothing is left behind.
    done = await _undo(db_session, meeting, admin, second)

    assert (done.restored_revisions, done.kept_revisions) == (len(hidden), 0)
    assert await _across_months(db_session, meeting) == []
    originals = await db_session.scalars(
        select(PassageRevisionOriginal).where(PassageRevisionOriginal.conversation_id == meeting.conversation_id)
    )
    assert list(originals) == []
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.redacted, edit.new_text) == (False, FIXED)
    assert not [r for r in await _history(db_session, meeting, reviewer) if r.redacted]
    assert await _redactions(db_session, meeting) == []


async def test_unplaced_words_are_kept_in_the_month_of_the_redaction_that_owns_them(
    db_session: AsyncSession, month_world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = month_world
    await _split(db_session, meeting, admin, 2, FIXED.index("we meet"), CUT_MS)
    first = await _redact(db_session, meeting, admin, SECRET, 2)
    # An edit takes the placeholder out, so the words have no place; a redaction in December covers the lineage.
    await _edit(db_session, meeting, admin, 2, "The vault code changed and")
    second = await _redact(db_session, meeting, admin, ROOM, 4)

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "hidden")
    row = await db_session.get(PassageRevision, ("meeting", out.revision_id))
    assert row is not None and month_of(row.id) == month_of(second.revision_id)
    kept = await db_session.scalar(
        select(PassageRevisionOriginal.redaction_id).where(PassageRevisionOriginal.revision_id == out.revision_id)
    )
    assert kept == second.id
    assert await _across_months(db_session, meeting) == []
    assert SECRET not in await _dumped(db_session, meeting, reviewer)
    assert (await _unredact_row(db_session, meeting, admin)).new_text == SECRET

    await _undo(db_session, meeting, admin, second)

    assert await _across_months(db_session, meeting) == []
    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == SECRET
    assert not [r for r in await _history(db_session, meeting, reviewer) if r.redacted]


async def test_a_purge_after_a_hand_over_deletes_the_words_in_every_month(
    db_session: AsyncSession, month_world: World
) -> None:
    _project, admin, _reviewer, _manager, meeting = month_world
    first, second = await _split_world(db_session, month_world)
    await _undo(db_session, meeting, admin, first)

    await _purge(db_session, meeting, admin, second)

    # Only the passage holds the words the undo put back; the rows handed to the purged redaction hold none.
    assert await _holding(db_session, meeting, SECRET) == ["passages"]
    assert await _holding(db_session, meeting, ROOM) == []
    assert await _across_months(db_session, meeting) == []


# ----------------------------------------------------------------------
# Restored counts and the audit id
# ----------------------------------------------------------------------


async def test_an_original_a_purge_already_emptied_is_not_counted_as_restored(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    purged = await _redact(db_session, meeting, admin, SECRET)
    await _edit(db_session, meeting, admin, 2, f"The vault code is [redacted] and we meet in {ROOM} at noon.")
    room = await _redact(db_session, meeting, admin, ROOM)
    # Purging the earlier redaction empties every original of the lineage, the later one's too.
    await _purge(db_session, meeting, admin, purged)

    out = await _undo(db_session, meeting, admin, room)

    assert (out.span_placed, out.restored_revisions, out.kept_revisions) == (True, 0, 0)
    assert await _text(db_session, meeting, 2) == f"The vault code is [redacted] and we meet in {ROOM} at noon."
    # The purged redaction still marks its own row as hidden; the undone one marks none.
    edits = [r for r in await _history(db_session, meeting, reviewer) if r.action == "edit_text"]
    assert [r.redacted for r in edits] == [True, False]


async def test_the_audit_event_names_the_unredact_row_as_it_was_at_the_undo(
    db_session: AsyncSession, month_world: World
) -> None:
    project, admin, reviewer, _manager, meeting = month_world
    first = await _redact(db_session, meeting, admin, SECRET, 2)
    await _edit(db_session, meeting, admin, 2, "The vault code changed and we meet in Saffron Hall.")
    out = await _undo(db_session, meeting, admin, first)
    assert out.unplaced == "shown"
    unredact = await _unredact_row(db_session, meeting, reviewer)
    assert unredact.id == out.revision_id and unredact.new_text == SECRET

    # A later redaction in another month hides the row and moves it, with a new id.
    await _split(db_session, meeting, admin, 2, len("The vault code changed and "), CUT_MS)
    await _redact(db_session, meeting, admin, ROOM, 4)

    (event,) = await _undo_events(db_session, project)
    moved = await _unredact_row(db_session, meeting, admin)
    assert moved.id != out.revision_id and month_of(moved.id) != month_of(out.revision_id)
    assert event.details["unredact_revision_id"] == str(out.revision_id)
    # The row is still found by the redaction it belongs to.
    assert (moved.details or {})["redaction_id"] == event.details["redaction_id"] == str(first.id)
    assert await _across_months(db_session, meeting) == []


# ----------------------------------------------------------------------
# A split or a merge between the redaction and the undo
# ----------------------------------------------------------------------


async def test_the_words_go_back_when_a_split_leaves_the_placeholder_in_the_first_part(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _split(db_session, meeting, admin, 2, len("The vault code is [redacted] and "))

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.unplaced, out.restored_revisions) == (True, None, 1)
    assert await _text(db_session, meeting, 2) == f"The vault code is {SECRET} and"
    assert await _text(db_session, meeting, 4) == f"we meet in {ROOM}."
    assert not [r for r in await _history(db_session, meeting, reviewer) if r.redacted]


async def test_words_whose_placeholder_a_split_moved_to_the_second_part_stay_readable_on_the_unredact_row(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _split(db_session, meeting, admin, 2, len("The vault code is "))
    assert await _text(db_session, meeting, 4) == f"[redacted] and we meet in {ROOM}."

    out = await _undo(db_session, meeting, admin, redaction)

    # The passage of the redaction no longer holds its placeholder, and no other redaction exists.
    assert (out.span_placed, out.unplaced) == (False, "shown")
    assert await _text(db_session, meeting, 4) == f"[redacted] and we meet in {ROOM}."
    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == SECRET
    assert await _redactions(db_session, meeting) == []


async def test_words_whose_passage_a_merge_took_in_stay_readable_on_the_unredact_row(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _merge(db_session, meeting, admin, 1)
    assert await _text(db_session, meeting, 2) is None

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.unplaced, out.restored_revisions) == (False, "shown", 1)
    assert "[redacted]" in str(await _text(db_session, meeting, 1))
    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == SECRET
    assert (await _edit_row(db_session, meeting, reviewer)).redacted is False


async def test_a_merge_that_joins_the_lineage_of_a_later_redaction_keeps_a_row_hidden_until_that_is_undone(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    first = await _redact(db_session, meeting, admin, SECRET)
    friday = await _redact(db_session, meeting, admin, "Friday", 3)
    # Passages 2 and 3 are one lineage from now on: the redaction of 3 would have hidden passage 2's history.
    await _merge(db_session, meeting, admin, 2)

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.restored_revisions, out.kept_revisions) == (True, 0, 1)
    assert SECRET in str(await _text(db_session, meeting, 2))
    assert (await _edit_row(db_session, meeting, reviewer)).redacted is True
    assert SECRET not in await _dumped(db_session, meeting, reviewer)

    done = await _undo(db_session, meeting, admin, friday)

    assert (done.restored_revisions, done.kept_revisions) == (1, 0)
    assert (done.span_placed, done.unplaced) == (False, "shown")
    edit = await _edit_row(db_session, meeting, reviewer)
    assert (edit.redacted, edit.new_text) == (False, FIXED)


# ----------------------------------------------------------------------
# The passage text length limit
# ----------------------------------------------------------------------

WORDS = "k" * 200


async def _long_world(db: AsyncSession, world: World, tail: int) -> PassageRedaction:
    """Passage 2 holds a redaction of 200 characters at its start, then a text of *tail* more characters."""
    _project, admin, _reviewer, _manager, meeting = world
    await _edit(db, meeting, admin, 2, f"{WORDS} end")
    redaction = await _redact(db, meeting, admin, WORDS)
    await _edit(db, meeting, admin, 2, "[redacted]" + "f" * tail)
    return redaction


async def test_words_that_fill_the_passage_to_its_limit_go_back(db_session: AsyncSession, world: World) -> None:
    _project, admin, _reviewer, _manager, meeting = world
    tail = TRANSCRIPT_MAX_PASSAGE_CHARS - len(WORDS)
    redaction = await _long_world(db_session, world, tail)

    out = await _undo(db_session, meeting, admin, redaction)

    assert out.span_placed is True
    assert await _text(db_session, meeting, 2) == WORDS + "f" * tail
    assert len(str(await _text(db_session, meeting, 2))) == TRANSCRIPT_MAX_PASSAGE_CHARS


async def test_words_that_would_pass_the_limit_stay_on_the_unredact_row(db_session: AsyncSession, world: World) -> None:
    project, admin, reviewer, _manager, meeting = world
    tail = TRANSCRIPT_MAX_PASSAGE_CHARS - len(WORDS) + 1
    redaction = await _long_world(db_session, world, tail)
    before = await _text(db_session, meeting, 2)

    out = await _undo(db_session, meeting, admin, redaction)

    assert (out.span_placed, out.unplaced) == (False, "shown")
    assert await _text(db_session, meeting, 2) == before
    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == WORDS
    (event,) = await _undo_events(db_session, project)
    assert WORDS not in str(event.details) and event.details["span_placed"] is False


async def test_words_too_long_for_the_passage_stay_hidden_while_another_redaction_covers_the_lineage(
    db_session: AsyncSession, world: World
) -> None:
    _project, admin, reviewer, _manager, meeting = world
    tail = TRANSCRIPT_MAX_PASSAGE_CHARS - len(WORDS) + 1
    first = await _long_world(db_session, world, tail)
    await _edit(db_session, meeting, admin, 2, "[redacted] " + "f" * tail)
    second = await _redact(db_session, meeting, admin, "f" * 10)

    out = await _undo(db_session, meeting, admin, first)

    assert (out.span_placed, out.unplaced) == (False, "hidden")
    assert WORDS not in await _dumped(db_session, meeting, reviewer)
    assert (await _unredact_row(db_session, meeting, admin)).new_text == WORDS

    await _undo(db_session, meeting, admin, second)

    assert (await _unredact_row(db_session, meeting, reviewer)).new_text == WORDS


# ----------------------------------------------------------------------
# The search hook
# ----------------------------------------------------------------------


@pytest.fixture
async def reindexed() -> AsyncIterator[list[tuple[list[str], str | None]]]:
    """Calls of the re-index hook: ``(changed passage ids, the text of the first one when it was called)``."""
    calls: list[tuple[list[str], str | None]] = []

    async def hook(
        session: AsyncSession,
        _conversation_id: int,
        changed: Sequence[UUID],
        _removed: Sequence[UUID],
        _actor: User,
        _written: Any = (),
    ) -> None:
        text = await session.scalar(select(Passage.text).where(Passage.id == changed[0])) if changed else None
        calls.append(([str(i) for i in changed], text))

    passage_hooks.register_reindex(hook)
    yield calls
    passage_hooks.unregister_reindex(hook)


async def test_an_undo_that_puts_words_back_reindexes_the_passage_with_the_words(
    db_session: AsyncSession, world: World, reindexed: list[tuple[list[str], str | None]]
) -> None:
    _project, admin, _reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    passage_id = await db_session.scalar(
        select(Passage.id).where(Passage.conversation_id == meeting.conversation_id, Passage.number == 2)
    )
    reindexed.clear()

    await _undo(db_session, meeting, admin, redaction)

    # Once, for that passage, and the index reads the text with the words in it (never the placeholder).
    assert reindexed == [([str(passage_id)], FIXED)]


async def test_an_undo_that_changes_no_text_does_not_reindex(
    db_session: AsyncSession, world: World, reindexed: list[tuple[list[str], str | None]]
) -> None:
    _project, admin, _reviewer, _manager, meeting = world
    redaction = await _redact(db_session, meeting, admin, SECRET)
    await _edit(db_session, meeting, admin, 2, "The vault code changed.")
    reindexed.clear()

    out = await _undo(db_session, meeting, admin, redaction)

    assert out.span_placed is False
    assert reindexed == []
