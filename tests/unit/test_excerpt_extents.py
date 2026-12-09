"""Where a merge puts a passage link's words (``excerpt_extents``): pure, no database."""

from __future__ import annotations

import uuid

import pytest

from specivo.conversations.services.excerpt_extents import Extent, Merge, MergeLayout, merged_extent

pytestmark = pytest.mark.unit

FIRST = "We ship the rollout on Friday."
SECOND = "Then we review the dashboards."
SHIFT = len(FIRST) + 1
LENGTH = SHIFT + len(SECOND)

A, B, X, C, D = (uuid.uuid4() for _ in range(5))


@pytest.fixture
def merge() -> Merge:
    return Merge(A, B, MergeLayout.of(FIRST, SECOND, SHIFT))


def _moved(extent: Extent, merge: Merge, *, follows_text: bool = False) -> Extent:
    return merged_extent(extent, merge, follows_text=follows_text)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # A range from the second passage: from its words, or from its offset in them.
        (Extent(B, None, C, None), Extent(A, SHIFT, C, None)),
        (Extent(B, 5, C, 7), Extent(A, SHIFT + 5, C, 7)),
        # A range to the first passage: up to its words, or to its offset in them.
        (Extent(X, 3, A, None), Extent(X, 3, A, len(FIRST))),
        (Extent(X, None, A, 7), Extent(X, None, A, 7)),
        # A range to the second passage: to the merged passage's end, or to its offset there.
        (Extent(X, None, B, None), Extent(X, None, A, None)),
        (Extent(X, None, B, 4), Extent(X, None, A, SHIFT + 4)),
        # A range from the first passage keeps its start; one without a start offset still has none.
        (Extent(A, 3, C, 2), Extent(A, 3, C, 2)),
        (Extent(A, None, C, None), Extent(A, None, C, None)),
        # A range of both: the span of its words in the merged passage, or all of it.
        (Extent(A, 12, B, 4), Extent(A, 12, None, SHIFT + 4)),
        (Extent(A, None, B, None), Extent(A, None, None, None)),
        # Links to one passage.
        (Extent(A, None, None, None), Extent(A, 0, None, len(FIRST))),
        (Extent(B, None, None, None), Extent(A, SHIFT, None, LENGTH)),
        (Extent(B, 0, None, 4), Extent(A, SHIFT, None, SHIFT + 4)),
        (Extent(A, 3, None, 7), Extent(A, 3, None, 7)),
    ],
)
def test_a_merge_keeps_each_link_to_its_words(merge: Merge, before: Extent, after: Extent) -> None:
    assert _moved(before, merge) == after


def test_a_rule_link_to_one_passage_stays_span_less(merge: Merge) -> None:
    assert _moved(Extent(B, None, None, None), merge, follows_text=True) == Extent(A, None, None, None)


def test_offsets_in_the_trimmed_whitespace_keep_to_the_words_next_to_them() -> None:
    first, second = f"{FIRST}  ", f"   {SECOND}"
    shift = len(FIRST) + 1 - 3
    merge = Merge(A, B, MergeLayout.of(first, second, shift))
    # A start in the first's trailing whitespace begins at the second's words.
    assert _moved(Extent(A, len(FIRST) + 1, C, None), merge) == Extent(A, len(FIRST) + 1, C, None)
    # An end in the second's leading whitespace stops at the first's words.
    assert _moved(Extent(X, None, B, 2), merge) == Extent(X, None, A, len(FIRST))
    # A start in the second's leading whitespace begins at its words.
    assert _moved(Extent(B, 1, C, None), merge) == Extent(A, len(FIRST) + 1, C, None)
    # A span of only whitespace: the words of its passage, and it says so.
    assert _moved(Extent(B, 0, None, 2), merge) == Extent(A, len(FIRST) + 1, None, len(FIRST) + 1 + len(SECOND), True)


def test_a_range_ending_on_a_first_passage_without_words_takes_the_merged_end_and_says_so() -> None:
    merge = Merge(A, B, MergeLayout.of("   ", SECOND, 0))
    assert _moved(Extent(X, None, A, None), merge) == Extent(X, None, A, None, dropped=True)
