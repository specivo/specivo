"""Pure rule of link spans after a text edit (``transcript_text.remap_spans``): carry the words or give up."""

from __future__ import annotations

import time

import pytest

from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from specivo.conversations.services import transcript_text
from specivo.conversations.services.transcript_text import remap_spans

pytestmark = pytest.mark.unit

WHOLE = (REDACTED_PLACEHOLDER,)


def _one(old: str, new: str, start: int, end: int) -> tuple[int, int] | None:
    return remap_spans(old, new, [(start, end)], WHOLE)[0]


def _quoted(old: str, new: str, start: int, end: int) -> str | None:
    span = _one(old, new, start, end)
    return None if span is None else new[span[0] : span[1]]


OLD = "We ship on Friday, then review the rollout."


@pytest.mark.parametrize(
    "new",
    [
        OLD,
        "Okay. We ship on Friday, then review the rollout.",  # text added before the span
        "We ship on Friday, then review the whole rollout plan.",  # text changed after the span
        "So, we ship on Friday, then we review it.",  # changed on both sides
    ],
)
def test_a_span_moves_with_its_words_when_the_text_changes_elsewhere(new: str) -> None:
    start = OLD.index("ship on Friday")
    assert _quoted(OLD, new, start, start + len("ship on Friday")) == "ship on Friday"


@pytest.mark.parametrize(
    "new",
    [
        "We ship on Monday, then review the rollout.",  # a word of the span changed
        "We ship on Fri day, then review the rollout.",  # a space typed inside it
        "We ship, then review the rollout.",  # its words deleted
    ],
)
def test_a_span_whose_words_changed_is_given_up(new: str) -> None:
    start = OLD.index("ship on Friday")
    assert _one(OLD, new, start, start + len("ship on Friday")) is None


def test_a_span_past_the_end_of_a_shortened_text_is_given_up() -> None:
    start = OLD.index("rollout")
    assert _one(OLD, "We ship on Friday.", start, start + len("rollout")) is None
    # A stale span reaching past the old text is cut to it first: here nothing of it is left.
    assert _one("Short.", "Short!", 10, 20) is None


def test_the_same_words_nearby_are_found_when_the_diff_loses_them() -> None:
    # A rewrite too long to diff: the quote is looked for where it was, within its own length.
    old = "a" * 1500 + " keep " + "b" * 1500
    start = old.index("keep")
    for moved_by in (0, 3, -4):
        new = "c" * (1500 + moved_by) + " keep " + "d" * 1500
        assert len(old) * len(new) > transcript_text.MAX_DIFF_CELLS
        assert _one(old, new, start, start + 4) == (start + moved_by, start + moved_by + 4)
    # Further away than its own length and said twice: ambiguous, given up.
    new = "c" * 1510 + " keep " + "d" * 1500 + " keep"
    assert _one(old, new, start, start + 4) is None


def test_thai_spans_stay_on_whole_characters() -> None:
    old = "ประชุมวันศุกร์ ส่งงานวันจันทร์"
    meeting = (0, len("ประชุม"))
    monday = (old.index("วันจันทร์"), len(old))
    new = "สวัสดีครับ " + old
    assert [new[s:e] for s, e in (span for span in remap_spans(old, new, [meeting, monday], WHOLE) if span)] == [
        "ประชุม",
        "วันจันทร์",
    ]
    # A tone mark typed onto the span's last letter changes its words: never half a character.
    assert _one("กา ดี", "ก่า ดี", 0, 1) is None
    # Every kept edge is a character boundary of the new text.
    edited = old.replace("ส่ง", "ส่งมอบ")
    for span in remap_spans(old, edited, [meeting, monday, (old.index("ส่ง"), old.index("ส่ง") + 3)], WHOLE):
        if span is not None:
            assert transcript_text._is_boundary(edited, span[0]) and transcript_text._is_boundary(edited, span[1])


def test_an_edge_inside_the_placeholder_covers_it_whole() -> None:
    old = f"pass {REDACTED_PLACEHOLDER} now"
    new = f"the pass {REDACTED_PLACEHOLDER} now"
    assert _quoted(old, new, 0, 9) == f"pass {REDACTED_PLACEHOLDER}"
    assert _quoted(old, new, 7, 12) == REDACTED_PLACEHOLDER
    assert _quoted(old, new, old.index("now"), len(old)) == "now"


def test_spans_are_mapped_in_order_with_one_comparison() -> None:
    old = "Alpha beta gamma delta."
    new = "Alpha gamma delta, beta."
    spans = [(0, 5), (6, 10), (old.index("gamma"), old.index("gamma") + 5)]
    assert [None if s is None else new[s[0] : s[1]] for s in remap_spans(old, new, spans, WHOLE)] == [
        "Alpha",
        "beta",  # moved past the diff's reach, but said only once
        "gamma",
    ]


def test_a_worst_case_edit_stays_bounded_and_gives_spans_up_cleanly() -> None:
    # The passage limit filled with one short word, a span on each of many places, and an edit that
    # shifts every word so neither the diff nor the common ends carry them: the nearby search runs for each.
    limit = 10_000
    old = ("ab " * (limit // 3))[:limit]
    new = "x" + old[:-1].replace("ab", "ba", 1)
    spans = [(at, at + 2) for at in range(0, limit - 3, 3)][: transcript_text.MAX_REMAPPED_SPANS + 50]
    began = time.perf_counter()
    mapped = remap_spans(old, new, spans, WHOLE)
    assert time.perf_counter() - began < 2.0
    assert len(mapped) == len(spans)
    # Past the cap: given up, so those links cover the whole passage.
    assert mapped[transcript_text.MAX_REMAPPED_SPANS :] == [None] * 50
    for span in mapped[: transcript_text.MAX_REMAPPED_SPANS]:
        assert span is None or new[span[0] : span[1]] == "ab"


def test_the_nearby_search_gives_up_after_its_tries() -> None:
    # Every occurrence of the quote near its old place cuts a Thai character: none is taken.
    quoted = "ก"
    new = "ก่" * 40
    assert transcript_text._nearby(new, quoted, 20) is None


def test_the_only_occurrence_is_taken_after_a_big_insertion() -> None:
    old = "q" * 1200 + " Mango " + "w" * 900
    new = "z" * 600 + old.replace("q", "x").replace("w", "y")
    start = old.index("Mango")
    assert len(old) * len(new) > transcript_text.MAX_DIFF_CELLS
    span = _one(old, new, start, start + 5)
    assert span is not None and new[span[0] : span[1]] == "Mango"
    # Said twice far from where it was: ambiguous, given up.
    assert _one(old, new + " Mango", start, start + 5) is None


@pytest.mark.parametrize(
    ("old", "new", "span", "quoted"),
    [
        ("Line one\r\nLine two", "Line one\r\nLine two!", (0, 9), None),  # ends between CR and LF
        ("Hi 👍 there", "Hi 👍🏽 there", (3, 4), None),  # a skin tone added to the emoji
        ("Team 👩‍👩 ok", "Team 👩‍👩‍👧 ok", (5, 8), None),  # the joined family grew
        ("Go 🇹🇭 now", "Then go 🇹🇭 now", (3, 5), "🇹🇭"),  # a flag moves whole
        ("Some words", "   ", (0, 4), None),  # only whitespace left
        ("Some words", "", (0, 4), None),  # nothing left
        ("Some words", "Some words!", (2, 2), None),  # an empty span
        ("Same same", "Well, same same", (5, 9), "same"),  # the same quote twice: the diff keeps its own
        (
            f"a {REDACTED_PLACEHOLDER} b {REDACTED_PLACEHOLDER} c",
            f"z a {REDACTED_PLACEHOLDER} b {REDACTED_PLACEHOLDER} c",
            (17, 21),
            REDACTED_PLACEHOLDER,  # an edge inside the second placeholder
        ),
    ],
)
def test_edge_cases(old: str, new: str, span: tuple[int, int], quoted: str | None) -> None:
    assert _quoted(old, new, *span) == quoted
