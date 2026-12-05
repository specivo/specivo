"""The context pack's pure rules: the score of each factor, the budget, excerpts, tie-breaks and the compact text."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services import context_pack_score as scoring
from specivo.services.context_pack import check_budget, check_sections
from specivo.services.context_pack_budget import allocate, estimate_tokens, shares
from specivo.services.context_pack_excerpt import page_excerpt
from specivo.services.context_pack_format import compact
from specivo.services.context_pack_score import Step

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 1, tzinfo=UTC)
CONFIRMED = {"origin": "similarity", "confirmation": "confirmed"}
EXPLICIT = {"origin": "person", "confirmation": "explicit"}
AGENT = {"origin": "similarity", "confirmation": "agent_confirmed"}
RULE = {"origin": "rule", "confirmation": "unconfirmed"}
LLM = {"origin": "llm", "confirmation": "unconfirmed"}
REJECTED = {"origin": "llm", "confirmation": "rejected"}


@pytest.mark.parametrize(
    ("step", "to_decision", "weight"),
    [
        (Step("typed_link", "documents"), False, 1.0),
        (Step("typed_link", "implements"), False, 1.0),
        (Step("typed_link", "see_also"), False, 0.5),
        (Step("decision_link", "implemented_by"), False, 1.0),
        (Step("decided_in"), False, 1.0),
        (Step("wiki_link"), True, 1.0),
        (Step("parent"), False, 0.8),
        (Step("child"), False, 0.8),
        (Step("relation", "blocks"), False, 0.8),
        (Step("relation", "blocked"), False, 0.8),
        (Step("relation", "precedes"), False, 0.8),
        (Step("relation", "follows"), False, 0.8),
        (Step("relation", "relates"), False, 0.6),
        (Step("relation", "duplicates"), False, 0.5),
        (Step("wiki_link"), False, 0.6),
        (Step("mention"), False, 0.6),
        (Step("mentions"), False, 0.3),
    ],
)
def test_kind_weight_table(step: Step, to_decision: bool, weight: float) -> None:
    assert scoring.kind_weight(step, to_decision=to_decision) == weight


@pytest.mark.parametrize(
    ("provenance", "mention", "expected"),
    [
        (None, None, 1.0),
        (EXPLICIT, None, 1.0),
        (CONFIRMED, None, 1.0),
        (AGENT, None, 0.9),
        (RULE, None, 0.8),
        (LLM, 0.72, 0.72),
        (LLM, None, 0.5),
        (REJECTED, 0.99, 0.0),
    ],
)
def test_confidence_table(provenance: dict | None, mention: float | None, expected: float) -> None:
    assert scoring.confidence(Step("mentions", None, provenance, mention)) == expected


def test_an_unconfirmed_llm_mention_counts_less_than_a_confirmed_one_and_a_rejected_one_nothing() -> None:
    def score(provenance: dict) -> float:
        step = Step("mentions", None, provenance, 0.9)
        return scoring.path_score([step], to_decision=False, last_change=NOW, now=NOW)

    confirmed = score({"origin": "llm", "confirmation": "confirmed"})
    assert confirmed > score(LLM) > score(REJECTED) == 0.0


def test_recency_halves_after_a_year_and_ignores_the_future() -> None:
    assert scoring.recency(NOW, NOW) == 1.0
    assert scoring.recency(NOW - timedelta(days=365), NOW) == pytest.approx(0.5)
    assert scoring.recency(NOW + timedelta(days=3), NOW) == 1.0
    assert scoring.recency(None, NOW) == 1.0


def test_two_hops_multiply_both_edges_and_halve() -> None:
    way = [Step("parent"), Step("typed_link", "implements", RULE)]
    assert scoring.path_score(way, to_decision=False, last_change=NOW, now=NOW) == pytest.approx(0.8 * 0.8 * 0.5)
    assert scoring.hop_factor(1) == 1.0 and scoring.hop_factor(2) == 0.5


def test_the_full_formula_with_the_similarity_bonus() -> None:
    year_old = NOW - timedelta(days=365)
    base = scoring.path_score([Step("relation", "relates", AGENT)], to_decision=False, last_change=year_old, now=NOW)
    assert base == pytest.approx(0.6 * 0.9 * 0.5)
    assert scoring.total(base, 0.5) == round(base + 0.15, scoring.SCORE_DIGITS)
    assert scoring.total(base, -0.4) == round(base, scoring.SCORE_DIGITS)  # never below 0
    assert scoring.total(base, None) == round(base, scoring.SCORE_DIGITS)  # level 0
    assert scoring.total(base, float("nan")) == round(base, scoring.SCORE_DIGITS)


def test_state_names_the_first_unconfirmed_origin() -> None:
    assert scoring.state([Step("parent"), Step("typed_link", "documents", CONFIRMED)]) == "confirmed"
    assert scoring.state([Step("mentions", None, LLM, 0.8)]) == "unconfirmed (llm)"


def test_ties_break_on_ref() -> None:
    items = [(0.5, "wiki:ACME/b"), (0.7, "ACME-9"), (0.5, "ACME-10"), (0.5, "wiki:ACME/a")]
    ordered = sorted(items, key=lambda pair: scoring.order_key(*pair))
    assert [ref for _score, ref in ordered] == ["ACME-9", "ACME-10", "wiki:ACME/a", "wiki:ACME/b"]


# -- budget ----------------------------------------------------------------------


@dataclass
class Line:
    ref: str
    tokens: int


def test_tokens_are_characters_over_four_rounded_up() -> None:
    assert [estimate_tokens("x" * n) for n in (0, 1, 4, 5, 400)] == [0, 1, 1, 2, 100]


def test_shares_scale_over_the_sections_asked_for() -> None:
    assert shares([("specs", 0.35), ("issues", 0.25)], 1200) == {"specs": 700, "issues": 500}
    assert shares([("suggested", 0.0)], 900) == {"suggested": 900}


def test_each_section_gets_its_share_and_the_unused_part_flows_on() -> None:
    sections = [
        ("specs", 0.5, [Line("a", 30), Line("b", 30)]),  # share 50, takes a, b does not fit
        ("issues", 0.3, [Line("c", 10)]),  # share 30 + 20 carried
        ("people", 0.2, [Line("d", 55), Line("e", 5)]),  # share 20 + 40 carried: d fits, then e
    ]
    out = allocate(sections, 100, max_items=10)
    assert [[line.ref for line in a.kept] for a in out] == [["a"], ["c"], ["d", "e"]]
    assert [a.omitted for a in out] == [1, 0, 0]
    assert sum(a.tokens for a in out) == 100


def test_an_item_larger_than_what_remains_is_skipped_and_smaller_ones_still_fit() -> None:
    (only,) = allocate([("specs", 1.0, [Line("big", 80), Line("huge", 200), Line("small", 15)])], 100, max_items=10)
    assert [line.ref for line in only.kept] == ["big", "small"]
    assert only.omitted == 1 and only.tokens == 95


def test_the_item_limit_counts_as_omitted() -> None:
    (only,) = allocate([("issues", 1.0, [Line(str(n), 1) for n in range(5)])], 100, max_items=3)
    assert [line.ref for line in only.kept] == ["0", "1", "2"] and only.omitted == 2


def test_a_section_without_a_share_gets_only_what_the_others_left() -> None:
    out = allocate(
        [("specs", 1.0, [Line("a", 90)]), ("suggested", 0.0, [Line("s", 20), Line("t", 10)])], 100, max_items=9
    )
    assert [line.ref for line in out[1].kept] == ["t"] and out[1].omitted == 1


def test_budget_and_sections_are_checked() -> None:
    assert check_budget(500) == 500 and check_budget(20_000) == 20_000
    for wrong in (499, 20_001, 0):
        with pytest.raises(ValidationError) as caught:
            check_budget(wrong)
        assert caught.value.field == "budget_tokens"
    assert check_sections(["people", "SPECS"]) == ["specs", "people"]
    assert check_sections(None)[:3] == ["specs", "decisions", "issues"]
    for wrong in (["bogus"], [], [" "]):
        with pytest.raises(ValidationError):
            check_sections(wrong)


# -- excerpts ----------------------------------------------------------------------

PAGE = """Lead paragraph about payments in general.

## Retries
Retries back off exponentially. See ACME-12 for the open work.

## Refunds
Refunds go through the ledger; ACME-120 tracks the report.
"""


def test_a_page_excerpt_is_the_section_that_names_the_root() -> None:
    assert page_excerpt(PAGE, ["ACME-12", "Payment retries"]) == (
        "Retries Retries back off exponentially. See ACME-12 for the open work."
    )


def test_a_key_inside_a_longer_key_does_not_count_and_the_title_matches_any_case() -> None:
    assert page_excerpt(PAGE, ["ACME-1"]).startswith("Lead paragraph")
    assert page_excerpt(PAGE, ["ACME-99", "the LEDGER"]) == (
        "Refunds Refunds go through the ledger; ACME-120 tracks the report."
    )


def test_without_a_naming_section_the_excerpt_is_the_beginning() -> None:
    assert page_excerpt(PAGE, ["ACME-77", "Unrelated title"]).startswith("Lead paragraph about payments")
    assert page_excerpt("", ["ACME-12"]) == ""


def test_an_excerpt_is_cut_at_a_word_with_an_ellipsis() -> None:
    long_page = "word " * 200
    excerpt = page_excerpt(long_page, [], limit=40)
    assert len(excerpt) <= 41 and excerpt.endswith("…")


# -- compact text ----------------------------------------------------------------------


def _pack() -> dict:
    item = {
        "ref": "wiki:ACME/spec",
        "type": "wiki_page",
        "title": "Spec\nFORGED",
        "status": None,
        "url": "/projects/ACME/wiki/spec/",
        "updated_at": None,
        "rank": 1,
        "score": 1.0,
        "hop": 1,
        "why": ["typed_link:documents"],
        "provenance": None,
        "state": "confirmed",
        "excerpt": "Retries back off.",
        "tokens": 12,
    }
    return {
        "subject": {
            "ref": "ACME-12",
            "type": "issue",
            "title": "Payments",
            "status": "New",
            "url": "",
            "project": "ACME",
        },
        "reader": "alex",
        "generated_at": "2026-12-01T00:00:00+00:00",
        "budget_tokens": 500,
        "used_tokens": 12,
        "token_estimate": "chars/4",
        "ai_level": 0,
        "sections": [{"name": "specs", "items": [item], "omitted": 2, "tokens": 12}],
        "gaps": [{"section": "glossary", "code": "concept_extraction_off"}],
        "truncated": False,
    }


def test_compact_lists_one_line_per_item_with_its_excerpt_and_the_gaps() -> None:
    text = compact(_pack())
    assert text.splitlines() == [
        "Context pack for ACME-12 Payments [New]",
        "Generated 2026-12-01T00:00:00+00:00 for alex; budget 500, used 12 tokens (chars/4); AI level 0",
        "## specs (1; 2 omitted)",
        "1. wiki:ACME/spec Spec FORGED; typed_link:documents; confirmed; 12 tokens",
        "   Retries back off.",
        "## gaps",
        "- glossary: concept_extraction_off",
    ]
