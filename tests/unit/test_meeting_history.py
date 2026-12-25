"""The History tab's rows of transcript revisions: who acted for whom, and the word diff of an edit (pure)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from specivo.conversations.schemas.people import ParticipantUserOut
from specivo.conversations.schemas.transcript_review import PassageRevisionOut
from specivo.services.meeting_history import DIFF_MAX_TOKENS, DiffPart, history_row, word_diff

pytestmark = pytest.mark.unit

ALEX = ParticipantUserOut(id=7, login="alex", name="Alex Kim")
AGENT = ParticipantUserOut(id=9, login="notes-agent", name="Notes agent")


def _rev(**fields: Any) -> PassageRevisionOut:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "action": "edit_text",
        "passage_number": 3,
        "old_text": "We ship on Friday.",
        "new_text": "We ship on Monday.",
        "old_speaker_id": None,
        "new_speaker_id": None,
        "details": {"numbers": [3]},
        "user": ALEX,
        "on_behalf_of": None,
        "via_api_key": False,
        "autonomous": False,
        "created_at": datetime(2026, 12, 3, 9, 0, tzinfo=UTC),
    }
    return PassageRevisionOut(**{**base, **fields})


def test_a_changed_word_is_one_word_removed_and_one_added() -> None:
    assert word_diff("We ship on Friday.", "We ship on Monday.") == (
        DiffPart("same", "We ship on "),
        DiffPart("removed", "Friday"),
        DiffPart("added", "Monday"),
        DiffPart("same", "."),
    )


def test_thai_text_diffs_by_word_runs() -> None:
    parts = word_diff("ประชุม วันจันทร์", "ประชุม วันศุกร์")
    assert parts[0] == DiffPart("same", "ประชุม ")
    assert {p.op for p in parts[1:]} == {"removed", "added"}


def test_an_unchanged_text_is_one_same_part_and_empty_sides_drop_out() -> None:
    assert word_diff("Hello.", "Hello.") == (DiffPart("same", "Hello."),)
    assert word_diff("", "New text") == (DiffPart("added", "New text"),)


def test_very_long_texts_show_old_and_new_whole() -> None:
    old = "word " * (DIFF_MAX_TOKENS + 1)
    assert word_diff(old, "short") == (DiffPart("removed", old), DiffPart("added", "short"))


def test_markup_stays_plain_text_in_the_parts() -> None:
    parts = word_diff("<b>old</b>", "<script>x</script>")
    assert "".join(p.text for p in parts if p.op != "removed") == "<script>x</script>"


def test_an_agent_acting_for_a_person_names_both() -> None:
    row = history_row(_rev(user=AGENT, on_behalf_of=ALEX, via_api_key=True), "Someone")
    assert (row.who, row.on_behalf_of, row.via_agent) == ("Notes agent", "Alex Kim", True)
    assert row.diff[1] == DiffPart("removed", "Friday")


def test_a_persons_own_key_reads_as_the_person() -> None:
    row = history_row(_rev(on_behalf_of=ALEX, via_api_key=True, own_key=True), "Someone")
    assert (row.who, row.on_behalf_of, row.via_agent) == ("Alex Kim", "", False)


def test_an_agent_and_its_person_without_ids_still_read_as_two() -> None:
    """A reader outside the project gets roles without ids: the ids cannot tell an own key from an agent."""
    member = ParticipantUserOut(id=None, login=None, name="a project member")
    agent = ParticipantUserOut(id=None, login=None, name="an agent")
    row = history_row(_rev(user=agent, on_behalf_of=member, via_api_key=True), "Someone")
    assert (row.who, row.on_behalf_of, row.via_agent) == ("an agent", "a project member", True)


def test_an_autonomous_agent_and_a_hidden_user() -> None:
    row = history_row(_rev(user=AGENT, via_api_key=True, autonomous=True), "Someone")
    assert row.via_agent and row.autonomous and not row.on_behalf_of
    assert history_row(_rev(user=None), "Someone").who == "Someone"


def test_split_merge_delete_and_speaker_details() -> None:
    split = history_row(
        _rev(action="split", details={"numbers": [3, 9], "new_number": 9, "second_text": "Tests first."}), "S"
    )
    assert (split.new_number, split.extra_text, split.numbers, split.diff) == (9, "Tests first.", (3, 9), ())
    merge = history_row(
        _rev(action="merge", new_text="A. B.", details={"numbers": [3, 4], "merged_number": 4, "merged_text": "B."}),
        "S",
    )
    assert (merge.merged_number, merge.extra_text) == (4, "A. B.")
    assert history_row(_rev(action="delete", new_text=None), "S").extra_text == "We ship on Friday."
    speaker = history_row(
        _rev(action="change_speaker", details={"numbers": [3], "old_speaker": "Alex", "new_speaker": "Priya"}), "S"
    )
    assert (speaker.old_speaker, speaker.new_speaker, speaker.extra_text) == ("Alex", "Priya", "")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("We ship Friday — tests first.", "We ship Monday… tests first!"),
        ("ไม่ใช่ วันนี้ 👍🏽 ok", "ใช่ วันนี้ 👍 ok\r\nnext"),
        ("a\\b|c", "a/b|c"),
    ],
)
def test_the_parts_rebuild_both_texts_exactly(old: str, new: str) -> None:
    parts = word_diff(old, new)
    assert "".join(p.text for p in parts if p.op != "added") == old
    assert "".join(p.text for p in parts if p.op != "removed") == new


def test_a_redaction_row_names_its_redaction_and_whether_it_was_purged() -> None:
    redaction_id = str(uuid.uuid4())
    kept = history_row(_rev(action="redact", details={"numbers": [2], "redaction_id": redaction_id}), "Someone")
    assert (kept.redaction_id, kept.purged) == (redaction_id, False)
    purged = history_row(
        _rev(action="redact", details={"numbers": [2], "redaction_id": redaction_id, "purged": True}), "Someone"
    )
    assert (purged.redaction_id, purged.purged) == (redaction_id, True)
    # Another action never offers a purge, whatever its details say.
    other = history_row(_rev(action="edit_text", details={"redaction_id": redaction_id, "purged": True}), "Someone")
    assert (other.redaction_id, other.purged) == ("", False)
