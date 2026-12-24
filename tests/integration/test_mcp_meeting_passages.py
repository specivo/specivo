"""The ``meetings`` MCP tools that correct passages and link them: ``specivo_edit_passage``, ``specivo_link_passage``.

Called through the registered tool functions with the API keys of non-admin
users. Every main path checks the answer **and** the stored state, read back
through the services (passages, the edit history, the passage links, the
issue). The stale-lock rule: a given ``lock_version`` that is out of date
refuses the change and changes nothing; without one the tool takes the
current version (the last change wins).
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.schemas.transcript import PassageOut
from specivo.conversations.schemas.transcript_review import PassageRedactIn, PassageRevisionOut
from specivo.core.utils import utcnow
from specivo.mcp.register.meeting_passages import specivo_edit_passage, specivo_link_passage
from specivo.mcp.register.meetings import specivo_create_meeting, specivo_import_transcript, specivo_show_meeting
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.passage_quote_copy import PassageQuoteCopy
from specivo.models.role import Role
from specivo.schemas.passage_link import PassageLinkOut
from specivo.services import acting_principal, passage_link_reads
from specivo.services.permission_service import clear_role_cache
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    content_lines,
    plain_transcript,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, add_issue, build_world

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

REF = "meeting:MMP/1"
#: Passage 3: a Thai greeting. Offset 2 falls between the consonant WO WAEN and its vowel mark MAI HAN-AKAT.
THAI = "สวัสดีครับ ทุกคน"
SECRET = "Saffron 7712"
TEXTS = {3: THAI, 4: f"The vault code is {SECRET} for now."}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MMP")
    for name in ("MMP Editor", "MMP Deleter"):
        role = (await db_session.execute(select(Role).where(Role.name == name))).scalar_one()
        role.permissions = [*role.permissions, "add_issues", "manage_decisions"]
    await db_session.commit()
    clear_role_cache(db_session)
    await call(
        w,
        "author",
        specivo_create_meeting,
        project_key="MMP",
        title="Release sync",
        starts_at="2026-12-03T10:00",
        timezone="Asia/Bangkok",
    )
    content = plain_transcript(4, extra=TEXTS)
    await call(w, "author", specivo_import_transcript, ref=REF, content=content, dry_run=False)
    return w


async def _meeting(db: AsyncSession, w: World, number: int = 1) -> Meeting:
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == w.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


async def _passages(db: AsyncSession, w: World, number: int = 1) -> dict[int, PassageOut]:
    conversation = await conversations.get(db, (await _meeting(db, w, number)).conversation_id)
    rows, _total = await conversations.TranscriptService().list_passages(
        db, conversation, w.user("author"), conversations.PassageFilters(), 0, 500
    )
    return {p.number: p for p in rows}


async def _history(db: AsyncSession, w: World, number: int = 1) -> list[PassageRevisionOut]:
    conversation = await conversations.get(db, (await _meeting(db, w, number)).conversation_id)
    rows, _total = await conversations.RevisionReader().list_for_reader(db, conversation, w.user("author"), limit=200)
    return rows


async def _links(db: AsyncSession, w: World, passage: int | None = None, number: int = 1) -> list[PassageLinkOut]:
    items, _total = await passage_link_reads.links_for_reader(
        db, await _meeting(db, w, number), w.user("author"), passage
    )
    return items


def _part_shape(link: PassageLinkOut) -> tuple[int, int | None, int | None, int | None]:
    [part] = link.parts
    return part.first, part.last, part.start_offset, part.end_offset


async def _edit(w: World, who: str = "author", **kwargs: Any) -> str:
    return await call(w, who, specivo_edit_passage, ref=REF, **kwargs)


async def _link(w: World, who: str = "author", **kwargs: Any) -> str:
    return await call(w, who, specivo_link_passage, ref=REF, **kwargs)


# ---------------------------------------------------------------------------
# Edit, split, merge, delete
# ---------------------------------------------------------------------------


async def test_an_edit_changes_the_text_and_the_history_names_the_agent_and_its_person(
    world: World, db_session: AsyncSession
) -> None:
    answer = await _edit(world, "agent_for_author", number=1, op="edit", text="We ship on Monday.")
    assert answer.startswith(f"Edited the text of p1 of {REF}.")
    assert "p1 [Alex Kim] We ship on Monday." in content_lines(answer)
    assert "Transcript status: imported." in answer
    assert (await _passages(db_session, world))[1].text == "We ship on Monday."
    edit = [r for r in await _history(db_session, world) if r.action == "edit_text"][-1]
    assert edit.passage_number == 1 and edit.new_text == "We ship on Monday."
    assert edit.user is not None and edit.user.id == world.user("agent_for_author").id
    assert edit.on_behalf_of is not None and edit.on_behalf_of.id == world.user("author").id
    assert edit.via_api_key and not edit.autonomous
    rows = [r for r in await audit_rows(db_session, world.user("agent_for_author").id, "resource_access")]
    row = next(r for r in rows if r.details.get("tool") == "edit_passage")
    assert row.details["op"] == "edit" and row.details["number"] == 1 and row.details["source"] == "mcp"
    assert row.details["on_behalf_of"] == world.user("author").id and row.agent_session_id is not None


async def test_a_speaker_label_edit_changes_only_the_speaker(world: World, db_session: AsyncSession) -> None:
    before = (await _passages(db_session, world))[2]
    answer = await _edit(world, number=2, op="edit", speaker_label="Dana Wong")
    assert answer.startswith(f"Edited the speaker of p2 of {REF}.")
    after = (await _passages(db_session, world))[2]
    assert after.speaker == "Dana Wong" and after.text == before.text
    assert [r.action for r in await _history(db_session, world)][-1] == "change_speaker"


async def test_split_returns_both_passages_and_keeps_later_numbers(world: World, db_session: AsyncSession) -> None:
    original = (await _passages(db_session, world))[2].text
    answer = await _edit(world, number=2, op="split", at=18)
    assert answer.startswith(f"Split p2 of {REF} at 18: p2 and p5 (the second part is new).")
    stored = await _passages(db_session, world)
    assert sorted(stored) == [1, 2, 3, 4, 5]
    assert [p.number for p in sorted(stored.values(), key=lambda p: p.position)] == [1, 2, 5, 3, 4]
    assert (stored[2].text, stored[5].text) == (original[:18], original[18:])
    lines = content_lines(answer)
    assert lines == [f"p2 [Nok Sriwan] {stored[2].text}", f"p5 [Nok Sriwan] {stored[5].text}"]
    assert f"lock_version: p2={stored[2].lock_version}, p5={stored[5].lock_version}" in answer


async def test_a_split_inside_a_thai_character_moves_to_its_start(world: World, db_session: AsyncSession) -> None:
    answer = await _edit(world, number=3, op="split", at=2)
    assert "p3 and p5" in answer
    stored = await _passages(db_session, world)
    # The cut moved back before WO WAEN, so its vowel mark stays on it.
    assert stored[3].text == "ส"
    assert stored[5].text == "วัสดีครับ ทุกคน"
    assert stored[3].text + stored[5].text == THAI


async def test_merge_needs_force_across_speakers_and_returns_the_merged_passage(
    world: World, db_session: AsyncSession
) -> None:
    different = await refused_fresh(db_session, world, "author", specivo_edit_passage, ref=REF, number=1, op="merge")
    assert "different speakers" in different
    assert sorted(await _passages(db_session, world)) == [1, 2, 3, 4]
    answer = await _edit(world, number=1, op="merge", force=True)
    assert answer.startswith(f"Merged p2 into p1 of {REF}; p2 no longer exists.")
    stored = await _passages(db_session, world)
    assert sorted(stored) == [1, 3, 4]
    assert stored[1].text == "Line 1 about the release plan. Line 2 about the release plan."
    assert content_lines(answer) == [f"p1 [Alex Kim] {stored[1].text}"]


async def test_a_linked_passage_is_not_deleted_until_unlinked(world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Rollout")
    await _link(world, number=4, op="link", other_ref="MMP-1")
    refusal = await refused_fresh(db_session, world, "author", specivo_edit_passage, ref=REF, number=4, op="delete")
    assert "p4 of meeting:MMP/1 is linked, so it was not deleted" in refusal and "op='unlink'" in refusal
    assert 4 in await _passages(db_session, world)
    await _link(world, number=4, op="unlink", other_ref="MMP-1")
    answer = await _edit(world, number=4, op="delete")
    assert answer.startswith(f"Deleted p4 of {REF}. Later passages keep their numbers.")
    assert sorted(await _passages(db_session, world)) == [1, 2, 3]
    assert [r.action for r in await _history(db_session, world)][-1] == "delete"


async def test_an_unknown_passage_number_is_named(world: World, db_session: AsyncSession) -> None:
    for op in ("edit", "split", "merge", "delete"):
        message = await refused_fresh(
            db_session, world, "author", specivo_edit_passage, ref=REF, number=99, op=op, text="x", at=1, force=True
        )
        assert message.endswith(f"{REF} has no passage p99"), message
    await add_issue(db_session, world, "Rollout")
    assert "has no passage p99" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=99, op="decision", title="t", statement="s"
    )
    assert "no passage" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=99, op="link", other_ref="MMP-1"
    )
    anchored = await refused_fresh(
        db_session, world, "author", specivo_edit_passage, ref=f"{REF}#p1", number=1, op="delete"
    )
    assert "A passage anchor has no meaning here" in anchored
    assert sorted(await _passages(db_session, world)) == [1, 2, 3, 4]


async def test_a_stale_lock_version_changes_nothing_and_none_takes_the_current_one(
    world: World, db_session: AsyncSession
) -> None:
    read = (await _passages(db_session, world))[1].lock_version
    first = await _edit(world, number=1, op="edit", text="First correction.", lock_version=read)
    assert first.startswith("Edited the text of p1")
    # Another edit with the version read before the first one: refused, nothing written.
    stale = await refused_fresh(
        db_session,
        world,
        "author",
        specivo_edit_passage,
        ref=REF,
        number=1,
        op="edit",
        text="Late edit.",
        lock_version=read,
    )
    assert f"p1 of {REF} was changed since lock_version {read}; nothing was changed." in stale
    assert (await _passages(db_session, world))[1].text == "First correction."
    stale_split = await refused_fresh(
        db_session, world, "author", specivo_edit_passage, ref=REF, number=1, op="split", at=3, lock_version=read
    )
    assert "was changed since" in stale_split and sorted(await _passages(db_session, world)) == [1, 2, 3, 4]
    # Without a version the tool takes the current one: the last change wins.
    await _edit(world, number=1, op="edit", text="Second correction.")
    assert (await _passages(db_session, world))[1].text == "Second correction."
    assert [r.new_text for r in await _history(db_session, world) if r.action == "edit_text"] == [
        "First correction.",
        "Second correction.",
    ]


async def test_an_edit_of_a_verified_transcript_unverifies_it(world: World, db_session: AsyncSession) -> None:
    await db_session.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == 1)
        .values(transcript_status="verified", verified_by_id=world.user("author").id, verified_at=utcnow())
    )
    await db_session.commit()
    answer = await _edit(world, number=2, op="edit", text="Corrected after the review.")
    assert "The transcript is no longer verified (status imported): a person has to verify it again." in answer
    meeting = await _meeting(db_session, world)
    assert meeting.transcript_status == "imported" and meeting.verified_by_id is None
    assert [r.action for r in await _history(db_session, world)][-2:] == ["edit_text", "unverify"]
    again = await _edit(world, number=2, op="edit", text="Corrected twice.")
    assert "no longer verified" not in again and "Transcript status: imported." in again


async def test_a_delete_of_a_verified_transcript_says_it_is_unverified(world: World, db_session: AsyncSession) -> None:
    await db_session.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == 1)
        .values(transcript_status="verified", verified_by_id=world.user("author").id, verified_at=utcnow())
    )
    await db_session.commit()
    answer = await _edit(world, number=1, op="delete")
    assert "no longer verified" in answer
    assert (await _meeting(db_session, world)).transcript_status == "imported"


async def test_redacted_words_never_come_back_through_the_tools(world: World, db_session: AsyncSession) -> None:
    meeting = await _meeting(db_session, world)
    passage = (await _passages(db_session, world))[4]
    start = passage.text.index(SECRET)
    with acting_principal.signed_in(world.user("author").id):
        await conversations.TranscriptReviewService().redact(
            db_session,
            await conversations.get(db_session, meeting.conversation_id),
            4,
            PassageRedactIn(start=start, end=start + len(SECRET), lock_version=passage.lock_version),
            world.user("author"),
        )
    await db_session.commit()
    # The manager holds "*" in the project, but through an API key sees the placeholder like everyone.
    answers = [
        await _edit(world, "manager", number=3, op="merge", force=True),
        # A global administrator's API key sees the placeholder too.
        await _edit(world, "admin", number=3, op="split", at=4),
        await _link(
            world,
            "manager",
            number=5,
            op="create_issue",
            subject="Vault follow-up",
            tracker="MMP Task",
            copy_quote=True,
        ),
    ]
    for answer in answers:
        # Block tags are random hex: leave them out, they could hold the digits by chance.
        text = re.sub(r"CONTENT [0-9a-f]{8,16}", "CONTENT", answer)
        assert SECRET not in text and "7712" not in text
    assert any("[redacted]" in answer for answer in answers)
    issue = await db_session.scalar(
        select(Issue).where(Issue.project_id == world.project.id, Issue.subject == "Vault follow-up")
    )
    # A meeting with a redaction never has its words copied: only the anchor, and the answer says why.
    assert issue is not None and issue.description == f"meeting:{world.project.key}/1#p5"
    assert "the meeting has redactions" in answers[2] and "the quote was not copied" in answers[2]


# ---------------------------------------------------------------------------
# Link, unlink, create an issue, outcomes
# ---------------------------------------------------------------------------


async def test_link_and_unlink_are_safe_to_repeat(world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Rollout")
    first = await _link(world, number=1, op="link", other_ref="MMP-1")
    assert first.startswith(f"Linked p1 of {REF}.")
    assert '-> MMP-1 "Rollout subject" (discussed)' in first
    stored = await _links(db_session, world, 1)
    assert [(k.target_ref, k.link_type, k.provenance.origin) for k in stored] == [("MMP-1", "discussed", "agent")]
    again = await _link(world, number=1, op="link", other_ref="MMP-1")
    assert again == f"p1 of {REF} is already linked to MMP-1 (discussed); nothing was changed."
    # The same passages again as parts, or as the excerpt the link printed, are the same selection.
    excerpt_id = stored[0].excerpt_id
    assert "is already linked" in await _link(world, op="link", other_ref="MMP-1", parts=[{"from": 1}])
    assert "is already linked" in await _link(world, op="link", other_ref="MMP-1", excerpt_id=excerpt_id)
    assert len(await _links(db_session, world, 1)) == 1
    removed = await _link(world, number=1, op="unlink", other_ref="MMP-1")
    assert removed == f"Removed 1 link of p1 of {REF} to MMP-1."
    assert await _links(db_session, world, 1) == []
    repeat = await _link(world, number=1, op="unlink", other_ref="MMP-1")
    assert repeat == f"p1 of {REF} was not linked to MMP-1; nothing was changed."
    assert await _links(db_session, world, 1) == []
    outcomes = [
        r.details["outcome"]
        for r in await audit_rows(db_session, world.user("author").id, "resource_access")
        if r.details.get("tool") == "link_passage"
    ]
    assert outcomes == ["linked", "already_linked", "already_linked", "already_linked", "unlinked", "not_linked"]


async def test_a_range_link_and_an_unlink_of_one_type(world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Rollout")
    answer = await _link(world, op="link", other_ref="MMP-1", parts=[{"from": 1, "to": 3}])
    assert "p1-p3 -> MMP-1" in answer
    await _link(world, number=1, op="link", other_ref="MMP-1", link_type="action_for")
    assert {(k.link_type, k.parts[0].last) for k in await _links(db_session, world, 1)} == {
        ("discussed", 3),
        ("action_for", None),
    }
    await _link(world, number=1, op="unlink", other_ref="MMP-1", link_type="action_for")
    assert [k.link_type for k in await _links(db_session, world, 1)] == ["discussed"]


async def test_a_link_takes_offsets_of_a_span_or_of_a_range(world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Rollout")
    words = TEXTS[4].index("vault")
    answer = await _link(
        world, op="link", other_ref="MMP-1", parts=[{"from": 4, "start_offset": words, "end_offset": words + 5}]
    )
    assert "p4 -> MMP-1" in answer
    # A range from the second Thai word of p3 to "The vault code" in p4 (an action of the same target).
    start, stop = THAI.index("ทุกคน"), len("The vault code")
    answer = await _link(
        world,
        op="link",
        other_ref="MMP-1",
        link_type="action_for",
        parts=[{"from": 3, "to": 4, "start_offset": start, "end_offset": stop}],
    )
    assert "p3-p4 -> MMP-1" in answer
    found = {_part_shape(k) for k in await _links(db_session, world)}
    assert found == {(4, None, words, words + 5), (3, 4, start, stop)}
    # An offset outside its passage, or offsets out of order, are refused and nothing is written.
    for bad in (
        {"from": 3, "to": 4, "end_offset": len(TEXTS[4]) + 1},
        {"from": 3, "start_offset": 6, "end_offset": 2},
    ):
        message = await refused_fresh(
            db_session, world, "author", specivo_link_passage, ref=REF, op="link", other_ref="MMP-1", parts=[bad]
        )
        assert "span" in message or "offset" in message, message
    # A selection is one of number, parts and excerpt_id; unlink takes a number only.
    both = await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, op="link", number=3, parts=[{"from": 3}],
        other_ref="MMP-1",
    )  # fmt: skip
    assert "Give one of number, parts or excerpt_id" in both
    unlink = await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, op="unlink", parts=[{"from": 3}],
        other_ref="MMP-1",
    )  # fmt: skip
    assert "op='unlink' takes number" in unlink
    assert len(await _links(db_session, world)) == 2


async def test_two_parts_are_one_link_and_one_quote_in_time_order(world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Rollout")
    answer = await _link(world, op="link", other_ref="MMP-1", parts=[{"from": 4}, {"from": 1, "to": 2}])
    assert "p1-p2, p4 -> MMP-1" in answer
    [stored] = await _links(db_session, world)
    assert [(p.first, p.last) for p in stored.parts] == [(1, 2), (4, None)]
    shown = await call(world, "author", specivo_show_meeting, ref=REF, include=["links", "excerpts"])
    assert f"excerpt {stored.excerpt_id} (p1-p2, p4) -> MMP-1" in shown
    assert f"excerpt {stored.excerpt_id}: p1-p2, p4 (agent)" in shown


async def test_a_target_the_caller_may_not_see_is_not_found(world: World, db_session: AsyncSession) -> None:
    hidden = await add_issue(db_session, world, "Private plan", private_by="manager")
    for op in ("link", "unlink"):
        message = await refused_fresh(
            db_session,
            world,
            "author",
            specivo_link_passage,
            ref=REF,
            number=1,
            op=op,
            other_ref=f"MMP-{hidden.sequence_number}",
        )
        assert "not found" in message and "Private plan" not in message
    assert await _links(db_session, world, 1) == []


async def test_create_issue_returns_the_key_and_copies_the_quote_of_an_open_meeting(
    world: World, db_session: AsyncSession
) -> None:
    answer = await _link(
        world, number=2, op="create_issue", subject="Write the rollout plan", tracker="mmp task", assignee="mmp_author"
    )
    assert answer.startswith(f"Created MMP-1 from p2 of {REF}: the quote was copied into the description.")
    issue = await db_session.scalar(
        select(Issue).where(Issue.project_id == world.project.id, Issue.sequence_number == 1)
    )
    assert issue is not None and issue.subject == "Write the rollout plan"
    assert issue.assigned_to_id == world.user("author").id and issue.tracker_id == world.tracker_id
    assert "Line 2 about the release plan." in (issue.description or "")
    assert [(k.target_ref, k.link_type) for k in await _links(db_session, world, 2)] == [("MMP-1", "created_from")]
    row = next(
        r
        for r in await audit_rows(db_session, world.user("author").id, "resource_access")
        if r.details.get("tool") == "link_passage"
    )
    assert row.details["outcome"] == "created" and row.details["created"] == "MMP-1"


async def test_create_issue_from_a_restricted_meeting_copies_the_quote_only_when_asked(
    world: World, db_session: AsyncSession
) -> None:
    await call(
        world,
        "author",
        specivo_create_meeting,
        project_key="MMP",
        title="Hiring round",
        starts_at="2026-12-04T10:00",
        timezone="Asia/Bangkok",
        visibility="participants",
        participants=[world.user("participant").login],
    )
    ref = "meeting:MMP/2"
    await call(
        world,
        "author",
        specivo_import_transcript,
        ref=ref,
        content="Alex Kim: The shortlist has three names.\n",
        dry_run=False,
    )
    plain = await call(
        world,
        "author",
        specivo_link_passage,
        ref=ref,
        number=1,
        op="create_issue",
        subject="Book interviews",
        tracker=str(world.tracker_id),
    )
    assert "the quote was not copied (copy_quote=true copies it)" in plain
    copied = await call(
        world,
        "author",
        specivo_link_passage,
        ref=ref,
        number=1,
        op="create_issue",
        subject="Send the shortlist",
        tracker=str(world.tracker_id),
        copy_quote=True,
    )
    assert "the quote was copied" in copied
    issues = {
        i.subject: i.description or ""
        for i in (await db_session.execute(select(Issue).where(Issue.project_id == world.project.id))).scalars()
    }
    assert "shortlist" not in issues["Book interviews"]
    assert "The shortlist has three names." in issues["Send the shortlist"]
    # Both are recorded: the quote as copied, the other as one that may hold the words.
    copies = await db_session.execute(
        select(Issue.subject, PassageQuoteCopy.quote_copy, PassageQuoteCopy.copied_numbers)
        .join(Issue, Issue.id == PassageQuoteCopy.issue_id)
        .where(Issue.project_id == world.project.id)
        .order_by(Issue.subject)
    )
    assert copies.all() == [("Book interviews", "unknown", [1]), ("Send the shortlist", "copied", [1])]


async def test_create_issue_needs_its_fields(world: World, db_session: AsyncSession) -> None:
    assert "needs subject" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="create_issue"
    )
    assert "needs tracker" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="create_issue", subject="Plan"
    )
    assert "Unknown tracker 'Nope'" in await refused_fresh(
        db_session,
        world,
        "author",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="Plan",
        tracker="Nope",
    )
    assert "Unknown user 'nobody_here' for assignee" in await refused_fresh(
        db_session,
        world,
        "author",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="Plan",
        tracker="MMP Task",
        assignee="nobody_here",
    )
    assert "needs other_ref" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="link"
    )


async def test_decisions_and_action_items_are_recorded_from_parts(world: World, db_session: AsyncSession) -> None:
    decided = await _link(
        world, op="decision", parts=[{"from": 3}, {"from": 1}], title="Ship on Monday", statement="We ship on Monday."
    )
    assert decided.startswith('Recorded decision:MMP/1 "Ship on Monday", decided in meeting:MMP/1')
    decision = await db_session.scalar(select(Decision).where(Decision.title == "Ship on Monday"))
    assert decision is not None and decision.source_excerpt_id is not None
    excerpt = (await conversations.excerpts_by_ids(db_session, [decision.source_excerpt_id]))[
        decision.source_excerpt_id
    ]
    assert [p.number for p in excerpt.parts] == [1, 3]
    assert decision.created_on_behalf_of_id == world.user("author").id

    item = await _link(world, op="action_item", number=2, text="Send the shortlist", due_date="2026-12-18")
    assert item.startswith("Added action item #") and "from p2: Send the shortlist" in item
    whole = await _link(world, op="action_item", text="Book the room")
    assert "for the whole meeting: Book the room" in whole
    shown = await call(world, "author", specivo_show_meeting, ref=REF, include=["action_items"])
    assert "(p2) due 2026-12-18 : Send the shortlist" in shown and "Book the room" in shown

    assert "needs title and statement" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="decision", title="x"
    )
    assert "needs text" in await refused_fresh(
        db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="action_item"
    )
    assert "permission to manage meetings" in await refused_fresh(
        db_session, world, "participant", specivo_link_passage, ref=REF, number=1, op="action_item", text="x"
    )


async def test_a_range_ending_on_a_passage_blocks_its_delete_until_unlinked_there(
    world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Rollout")
    await _link(world, op="link", other_ref="MMP-1", parts=[{"from": 1, "to": 3}])
    refusal = await refused_fresh(db_session, world, "author", specivo_edit_passage, ref=REF, number=3, op="delete")
    assert "p3 of meeting:MMP/1 is linked" in refusal and "Linked to: MMP-1 (p1-p3)." in refusal
    assert 3 in await _passages(db_session, world)
    assert await _link(world, number=3, op="unlink", other_ref="MMP-1") == f"Removed 1 link of p3 of {REF} to MMP-1."
    assert await _links(db_session, world) == []
    assert (await _edit(world, number=3, op="delete")).startswith(f"Deleted p3 of {REF}.")
    assert sorted(await _passages(db_session, world)) == [1, 2, 4]


async def test_an_edit_that_changes_nothing_writes_nothing(world: World, db_session: AsyncSession) -> None:
    before = len(await _history(db_session, world))
    same = await _edit(world, number=1, op="edit", text="Line 1 about the release plan.", speaker_label="Alex Kim")
    assert same == f"p1 of {REF} already reads like that; nothing was changed."
    assert len(await _history(db_session, world)) == before


async def test_a_stale_lock_version_refuses_merge_and_delete(world: World, db_session: AsyncSession) -> None:
    read = (await _passages(db_session, world))[1].lock_version
    await _edit(world, number=1, op="edit", text="Changed meanwhile.")
    for op in ("merge", "delete"):
        stale = await refused_fresh(
            db_session, world, "author", specivo_edit_passage, ref=REF, number=1, op=op, force=True, lock_version=read
        )
        assert f"was changed since lock_version {read}; nothing was changed." in stale
    assert sorted(await _passages(db_session, world)) == [1, 2, 3, 4]


async def test_an_existing_link_to_a_hidden_target_is_not_found_and_stays(
    world: World, db_session: AsyncSession
) -> None:
    hidden = await add_issue(db_session, world, "Private plan", private_by="manager")
    key = f"MMP-{hidden.sequence_number}"
    await _link(world, "manager", number=1, op="link", other_ref=key)
    for target in (key, "MMP-999"):
        message = await refused_fresh(
            db_session, world, "author", specivo_link_passage, ref=REF, number=1, op="unlink", other_ref=target
        )
        assert message.endswith("not found"), message
        assert "Private plan" not in message
    assert await db_session.scalar(select(func.count()).select_from(PassageLink)) == 1


async def test_an_assignee_id_must_name_a_user_the_caller_may_name(world: World, db_session: AsyncSession) -> None:
    missing = await refused_fresh(
        db_session,
        world,
        "author",
        specivo_link_passage,
        ref=REF,
        number=1,
        op="create_issue",
        subject="Plan",
        tracker="MMP Task",
        assignee="99999999",
    )
    assert "Unknown user '99999999' for assignee" in missing
    author_id = world.user("author").id
    created = await _link(
        world, number=1, op="create_issue", subject="Plan", tracker="MMP Task", assignee=str(author_id)
    )
    assert created.startswith("Created MMP-1")
    issue = await db_session.scalar(select(Issue).where(Issue.project_id == world.project.id))
    assert issue is not None and issue.assigned_to_id == author_id
