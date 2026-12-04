"""Pure rules of passage links: which issue keys the rule reads, quote cutting, merged spans, Markdown escaping."""

from __future__ import annotations

import uuid

import pytest

from specivo.conversations.services.transcript_review import _merge_shift
from specivo.conversations.services.transcript_text import join_texts
from specivo.services.passage_link_extents import Extent, Merge, MergeLayout, union
from specivo.services.passage_link_reads import QUOTE_MAX_CHARS, cut_quote, span_text
from specivo.services.passage_link_rules import MAX_KEYS_PER_PASSAGE, keys_in
from specivo.services.passage_link_service import escape_markdown

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("we should close ACME-17 first", ["ACME-17"]),
        ("close ACME-17.", ["ACME-17"]),
        ("(ACME-17)", ["ACME-17"]),
        ("ACME-17, ACME-17 and BETA-2", ["ACME-17", "BETA-2"]),
        # Another key, not ACME-17: the rule links it only when such an issue exists.
        ("XACME-17", ["XACME-17"]),
        # The Markdown autolinker's rule: lower case is not a key.
        ("acme-17", []),
        ("ACME-17x", []),
        ("path/ACME-17", []),
        ("A-1 is too short a key", []),
    ],
)
def test_keys_follow_the_autolink_rule(text: str, keys: list[str]) -> None:
    assert keys_in(text) == keys


def test_keys_of_one_passage_are_capped() -> None:
    text = " ".join(f"ACME-{n}" for n in range(1, MAX_KEYS_PER_PASSAGE + 20))
    assert len(keys_in(text)) == MAX_KEYS_PER_PASSAGE


def test_a_quote_is_cut_at_a_character_boundary() -> None:
    assert cut_quote("  Short.  ") == ("Short.", False)
    # Thai: a vowel or tone mark is never cut off its consonant.
    thai = "ก่" * 400
    quoted, cut = cut_quote(thai)
    assert cut is True
    assert len(quoted) <= QUOTE_MAX_CHARS
    assert quoted.endswith("ก่")


def test_span_text_reads_the_span_or_the_whole() -> None:
    assert span_text("The code is [redacted].", 4, 8) == "code"
    assert span_text("Whole.", None, None) == "Whole."


@pytest.mark.parametrize(
    ("first", "second", "shift", "layout"),
    [
        # "One two. Three four.": each passage's own words.
        ("One two.", "Three four.", 9, (20, (0, 8), (9, 20))),
        # The whitespace at the join is trimmed: "Alpha Beta".
        ("Alpha  ", "  Beta", 4, (10, (0, 5), (6, 10))),
        # A second passage of only whitespace: the first's words are the whole merged text.
        ("Alpha", "   ", 2, (5, None, None)),
    ],
)
def test_a_merge_layout_places_each_passage_s_words(
    first: str, second: str, shift: int, layout: tuple[int, tuple[int, int] | None, tuple[int, int] | None]
) -> None:
    found = MergeLayout.of(first, second, shift)
    assert (found.length, found.first, found.second) == layout


@pytest.mark.parametrize("first", ["One two.", "  One two.  ", "One", " ", ""])
@pytest.mark.parametrize("second", ["Three four.", "   Three four. ", "x", "  ", ""])
def test_a_merge_layout_matches_the_merged_text(first: str, second: str) -> None:
    merged = join_texts(first, second)
    layout = MergeLayout.of(first, second, _merge_shift(first, second))
    assert layout.length == len(merged)
    for span, words in ((layout.first, first.rstrip()), (layout.second, second.lstrip())):
        if span is None:
            # No words, or all of the merged text: a link to that passage stays span-less.
            assert not words.strip() or merged.strip() == words.strip()
        else:
            assert merged[span[0] : span[1]] == words
    # What the merge trims: the first passage's text after first_end, the second's first lead code points.
    assert merged[: layout.first_end] == first.rstrip()
    assert second[layout.lead :] == second.lstrip()


@pytest.mark.parametrize(
    ("spans", "covered"),
    [
        ([(0, 3), (9, 14)], (0, 14)),
        ([(12, 14), (1, 2)], (1, 14)),
        # The words of both passages are the whole merged text: no span.
        ([(0, 8), (9, 20)], (None, None)),
        ([(0, 3), None], (None, None)),
        ([None, None], (None, None)),
    ],
)
def test_folded_links_cover_both_spans(
    spans: list[tuple[int, int] | None], covered: tuple[int | None, int | None]
) -> None:
    first = uuid.uuid4()
    merge = Merge(first, uuid.uuid4(), MergeLayout.of("One two.", "Three four.", 9))
    kept, other = (Extent(first, span[0], None, span[1]) if span else Extent(first, None, None, None) for span in spans)
    found = union(kept, other, merge, None)
    assert (found.start, found.end, found.end_passage_id) == (*covered, None)


def test_markdown_in_a_quote_is_escaped() -> None:
    assert escape_markdown("![x](http://e.test/a.png) *b* [redacted]") == (
        "\\!\\[x\\]\\(http://e.test/a.png\\) \\*b\\* \\[redacted\\]"
    )
    assert escape_markdown("- not a list") == "\\- not a list"
    assert escape_markdown("12. not a list") == "12\\. not a list"
    # Keys stay keys, so the issue's text links them.
    assert escape_markdown("close ACME-17 first.") == "close ACME-17 first."


def test_a_quote_mentions_nobody_and_draws_no_rules() -> None:
    from specivo.services.mention_service import _MENTION_RE

    assert not _MENTION_RE.search(escape_markdown("ask @alice about it"))
    assert escape_markdown("---") == "\\-\\-\\-"
    assert escape_markdown("===") == "\\=\\=\\="
    assert escape_markdown("a - b = c") == "a - b = c"
