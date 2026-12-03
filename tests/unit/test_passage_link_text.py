"""Pure rules of passage links: which issue keys the rule reads, quote cutting, span unions, Markdown escaping."""

from __future__ import annotations

import pytest

from specivo.conversations.services.passage_link_hooks import _union
from specivo.conversations.services.passage_link_reads import QUOTE_MAX_CHARS, cut_quote, span_text
from specivo.conversations.services.passage_link_rules import MAX_KEYS_PER_PASSAGE, keys_in
from specivo.conversations.services.passage_link_service import escape_markdown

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
    ("spans", "union"),
    [
        ([(0, 3), (5, 9)], (0, 9)),
        ([(4, 6), (1, 2)], (1, 6)),
        ([(0, 3), None], (None, None)),
        ([None, None], (None, None)),
    ],
)
def test_folded_links_cover_both_spans(
    spans: list[tuple[int, int] | None], union: tuple[int | None, int | None]
) -> None:
    assert _union(spans) == union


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
