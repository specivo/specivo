"""Split points, time division and text joining of transcript review, without a database.

Thai text puts vowel and tone marks on top of and below a consonant, and
``SARA AM`` after it; a split between the consonant and its marks would leave
a mark at the start of the second part. Emoji join modifiers and zero-width
joiners the same way. These tests split at every offset of such text and
check that no part starts with a character that belongs to the one before.
"""

from __future__ import annotations

import unicodedata

import pytest

from specivo.conversations.services.transcript_text import (
    BadSpanError,
    BadSplitPointError,
    join_texts,
    merged_times,
    point_in_range,
    redaction_span,
    safe_split_point,
    split_text,
    split_time,
    split_times,
)

pytestmark = pytest.mark.unit

THAI = "น้ำแข็งเย็นมาก ขอบคุณครับ"  # "The ice is very cold. Thank you."
FAMILY = "Hi 👩‍👩‍👧 there"
THUMBS = "Yes 👍🏽 done"


def _starts_with_mark(text: str) -> bool:
    return bool(text) and (unicodedata.category(text[0]) in {"Mn", "Mc", "Me"} or text[0] in "ำ‍")


def test_sentence_boundary_split_trims_the_space() -> None:
    text = "We ship Friday. Tests first."
    assert split_text(text, 15) == ("We ship Friday.", "Tests first.")
    assert split_text(text, 16) == ("We ship Friday.", "Tests first.")


@pytest.mark.parametrize("at", [0, -1, 28, 29, 100])
def test_points_outside_the_text_are_refused(at: int) -> None:
    with pytest.raises(BadSplitPointError):
        split_text("We ship Friday. Tests first.", at)


def test_a_point_that_leaves_only_whitespace_is_refused() -> None:
    with pytest.raises(BadSplitPointError):
        split_text("Hello   ", 6)
    with pytest.raises(BadSplitPointError):
        split_text("   Hello", 2)


def test_thai_marks_stay_with_their_consonant() -> None:
    # น (0) ้ (1) ำ (2) แ (3): offsets 1 and 2 fall inside "น้ำ".
    assert safe_split_point(THAI, 1) == 3
    assert safe_split_point(THAI, 2) == 3
    assert safe_split_point(THAI, 3) == 3
    # "แข็ง": ข (4) ็ (5) ง (6); a split before the mark moves back before ข.
    assert safe_split_point(THAI, 5) == 4


@pytest.mark.parametrize("text", [THAI, FAMILY, THUMBS, "ไม้ไผ่ ก้าวหน้า"])
def test_no_split_anywhere_starts_a_part_with_a_joining_character(text: str) -> None:
    for at in range(1, len(text)):
        try:
            first, second = split_text(text, at)
        except BadSplitPointError:
            continue
        assert not _starts_with_mark(second), (text, at, second)
        assert text.startswith(first) and text.endswith(second)
        assert not text[len(first) : len(text) - len(second)].strip()


def test_emoji_modifiers_and_joiners_are_not_split() -> None:
    skin = THUMBS.index("🏽")
    assert safe_split_point(THUMBS, skin) == skin - 1
    joiner = FAMILY.index("‍")
    # Inside the family sequence: back to the start of the first woman.
    assert safe_split_point(FAMILY, joiner) == 3
    assert safe_split_point(FAMILY, joiner + 1) == 3


def test_a_surrogate_pair_built_in_code_is_not_split() -> None:
    text = "a" + chr(0xD83D) + chr(0xDE00) + "b"  # a UTF-16 surrogate pair as two code points
    assert safe_split_point(text, 2) == 1


def test_a_point_inside_the_first_character_moves_forward() -> None:
    assert safe_split_point("น้ำ ok", 1) == 3


def test_a_text_that_is_one_character_cannot_be_split() -> None:
    with pytest.raises(BadSplitPointError):
        safe_split_point("น้ำ", 1)


def test_crlf_is_one_boundary() -> None:
    assert safe_split_point("ab\r\ncd", 3) == 2


def test_proportional_time_split() -> None:
    assert split_time(10_000, 14_000, 15, 28) == 12_143
    assert split_time(0, 1_000, 1, 2) == 500
    assert split_time(None, 14_000, 3, 10) is None
    assert split_time(10_000, None, 3, 10) is None


def test_split_times_meet_at_one_point() -> None:
    assert split_times(10_000, 14_000, 12_000) == ((10_000, 12_000), (12_000, 14_000))
    assert split_times(None, None, None) == ((None, None), (None, None))
    assert split_times(10_000, None, None) == ((10_000, None), (None, None))


def test_point_in_range() -> None:
    assert point_in_range(10, 20, 10) and point_in_range(10, 20, 20) and point_in_range(10, 20, 15)
    assert not point_in_range(10, 20, 9) and not point_in_range(10, 20, 21)
    assert point_in_range(None, None, 5)


def test_join_texts() -> None:
    assert join_texts("We ship Friday.", "Tests first.") == "We ship Friday. Tests first."
    assert join_texts("We ship Friday.  ", "  Tests first.") == "We ship Friday. Tests first."
    assert join_texts("สวัสดีครับ", "ทุกคน") == "สวัสดีครับ ทุกคน"


def test_merged_times() -> None:
    assert merged_times((10, 20), (30, 40)) == (10, 40)
    assert merged_times((None, None), (30, 40)) == (30, 40)
    assert merged_times((10, 20), (None, None)) == (10, 20)
    assert merged_times((None, None), (None, None)) == (None, None)
    assert merged_times((50, 60), (10, 20)) == (50, 50)


def test_a_flag_is_never_split() -> None:
    th = chr(0x1F1F9) + chr(0x1F1ED)  # the flag of Thailand: two regional indicators
    jp = chr(0x1F1EF) + chr(0x1F1F5)
    text = f"Hi {th} there"
    assert safe_split_point(text, 4) == 3
    assert split_text(text, 4) == ("Hi", f"{th} there")
    # Two flags in a row: the cut may fall between them, not inside either.
    two = f"a{th}{jp}b"
    assert safe_split_point(two, 2) == 1
    assert safe_split_point(two, 3) == 3
    assert safe_split_point(two, 4) == 3
    # A flag at the start moves forward past it.
    assert safe_split_point(f"{th} ok", 1) == 2


# ---------------------------------------------------------------------------
# Redaction spans
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [THAI, FAMILY])
def test_a_redaction_span_never_leaves_part_of_a_character_visible(text: str) -> None:
    """Every span of the text, hidden, leaves no mark or joined half next to the placeholder."""
    for start in range(len(text)):
        for end in range(start + 1, len(text) + 1):
            low, high = redaction_span(text, start, end)
            assert low <= start and high >= end
            kept = text[:low] + "[redacted]" + text[high:]
            if high < len(text):
                assert unicodedata.category(text[high]) not in {"Mn", "Mc", "Me"} and text[high] != "\u0e33"
                assert text[high - 1] != "\u200d"
            assert low == 0 or text[low - 1] != "\u200d", kept


@pytest.mark.parametrize(("start", "end"), [(-1, 3), (3, 3), (4, 2), (0, len(THAI) + 1)])
def test_an_empty_or_outside_redaction_span_is_refused(start: int, end: int) -> None:
    with pytest.raises(BadSpanError):
        redaction_span(THAI, start, end)


def test_a_whole_text_span_stays_whole() -> None:
    assert redaction_span(THAI, 0, len(THAI)) == (0, len(THAI))
