"""The glossary matcher's rules as a table: terms, a text, and the exact matches with their spans.

Every expected match is checked against the text itself (``text[start:end]``), and passages are
checked against the source slice, so a test cannot pass on "a match exists".
"""

from __future__ import annotations

import random
import time

import pytest

from specivo.services.glossary_matcher import (
    PASSAGE_CONTEXT,
    TermSpec,
    compile_terms,
    find_matches,
    hits_by_concept,
    passage_of,
)
from specivo.services.glossary_text import MASK, fold, issue_text, mask_code_and_urls, page_text

pytestmark = pytest.mark.unit

SSO, CI, SIGN_ON, SINGLE_SIGN_ON, THAI_LOGIN, TICKET = 1, 2, 3, 4, 5, 6

TERMS = [
    TermSpec(SSO, "SSO"),
    TermSpec(CI, "CI", match_case=True),
    TermSpec(SIGN_ON, "sign-on"),
    TermSpec(SINGLE_SIGN_ON, "single sign-on"),
    TermSpec(THAI_LOGIN, "ระบบลงชื่อเข้าใช้"),
    TermSpec(TICKET, "Ticket queue"),
]


def _found(text: str, terms: list[TermSpec] | None = None) -> list[tuple[int, str, int]]:
    """``(concept, text[start:end], start)`` of each match."""
    compiled = compile_terms(terms or TERMS)
    return [(m.concept_id, text[m.start : m.end], m.start) for m in find_matches(text, compiled)]


CASES: list[tuple[str, str, list[tuple[int, str, int]]]] = [
    # 1. Not case-sensitive; no match inside a word.
    ("lower case", "enable sso for staff", [(SSO, "sso", 7)]),
    ("inside words", "a crossover and SSOT and ssoish", []),
    # 2. match_case.
    ("match case", "CI pipeline, ci and CIRCLE", [(CI, "CI", 0)]),
    # Punctuation neighbours, not only spaces.
    ("comma", "SSO, then", [(SSO, "SSO", 0)]),
    ("parentheses", "login (SSO) works", [(SSO, "SSO", 7)]),
    ("possessive", "SSO's page", [(SSO, "SSO", 0)]),
    ("quoted and slashed", 'say "SSO"/SSO.', [(SSO, "SSO", 5), (SSO, "SSO", 10)]),
    ("underscore", "set sso_enabled and _sso", []),
    ("digit neighbour", "sso2 and 2sso", []),
    ("hyphen neighbour", "sso-based login, pre-sso", [(SSO, "sso", 0), (SSO, "sso", 21)]),
    # 5. The longer of two overlapping terms.
    ("longest wins", "Use single sign-on today", [(SINGLE_SIGN_ON, "single sign-on", 4)]),
    ("shorter alone", "the sign-on page", [(SIGN_ON, "sign-on", 4)]),
    ("white space runs", "single\n   sign-on", [(SINGLE_SIGN_ON, "single\n   sign-on", 0)]),
    ("not across a blank line", "single\n\nsign-on", [(SIGN_ON, "sign-on", 8)]),
    ("hyphen inside term not a space", "single sign on", []),
    # NFKC: full-width letters.
    ("full width", "ＳＳＯ is on", [(SSO, "ＳＳＯ", 0)]),
    ("full width match case", "ＣＩ runs", [(CI, "ＣＩ", 0)]),
    # Text edges.
    ("start and end", "SSO", [(SSO, "SSO", 0)]),
    ("end of text", "we need sso", [(SSO, "sso", 8)]),
    ("empty", "", []),
    # 4. Thai inside a Thai sentence without spaces.
    ("thai in a sentence", "เปิดใช้ระบบลงชื่อเข้าใช้สำหรับพนักงาน", [(THAI_LOGIN, "ระบบลงชื่อเข้าใช้", 7)]),
    ("thai next to latin", "SSOระบบลงชื่อเข้าใช้", [(THAI_LOGIN, "ระบบลงชื่อเข้าใช้", 3)]),
    # 3. Code and URLs.
    ("code span", "use `sso` here", []),
    ("double backtick span", "use ``a ` sso`` here", []),
    ("fenced block", "intro\n```\nsso\n```\nafter", []),
    ("tilde fence", "~~~python\nsso = 1\n~~~", []),
    ("unclosed fence is text", "```\nsso", [(SSO, "sso", 4)]),
    ("fence closed only by the same fence", "````\n```\nsso\n````\nsso", [(SSO, "sso", 18)]),
    ("unpaired backticks are text", "a ` b `` sso", [(SSO, "sso", 9)]),
    ("escaped backtick opens nothing", "\\`sso` and `x`", [(SSO, "sso", 2)]),
    ("indented block", "Text\n\n    sso = True\n\nmore", []),
    ("indented list continuation", "- item\n\n    about sso", [(SSO, "sso", 18)]),
    ("bare url", "see https://example.com/sso/login now", []),
    ("www url", "see www.sso.example.com", []),
    ("autolink", "<https://example.com/sso>", []),
    ("link text not target", "[SSO guide](https://example.com/sso)", [(SSO, "SSO", 1)]),
    ("relative target", "[guide](/wiki/sso)", []),
    ("reference definition", "[guide]: https://example.com/sso", []),
    ("after code", "`x` and sso", [(SSO, "sso", 8)]),
    ("no match across masked code", "single `x` sign-on", [(SIGN_ON, "sign-on", 11)]),
    # Several words, any case.
    ("phrase", "the TICKET QUEUE is long", [(TICKET, "TICKET QUEUE", 4)]),
]


@pytest.mark.parametrize(("text", "expected"), [(t, e) for _n, t, e in CASES], ids=[n for n, _t, _e in CASES])
def test_matches(text: str, expected: list[tuple[int, str, int]]) -> None:
    assert _found(text) == expected


def test_spans_and_passages_are_slices_of_the_source_text() -> None:
    text = issue_text("Login: SSO", ("x" * 200) + " then SSO again and single sign-on " + ("y" * 200))
    hits = hits_by_concept(text, compile_terms(TERMS))
    sso = hits[SSO]
    assert sso.match_count == 2
    assert (sso.span_start, sso.span_end) == (7, 10) and text[sso.span_start : sso.span_end] == "SSO"
    assert sso.passage == text[0 : 10 + PASSAGE_CONTEXT]
    later = hits[SINGLE_SIGN_ON]
    assert text[later.span_start : later.span_end] == "single sign-on"
    assert later.passage == text[later.span_start - PASSAGE_CONTEXT : later.span_end + PASSAGE_CONTEXT]
    assert later.passage == passage_of(text, later.span_start, later.span_end)
    assert SIGN_ON not in hits  # inside the longer term


def test_spans_map_back_through_folding_that_changes_length() -> None:
    # "ﬁ" (one character) folds to "fi"; the Thai and full-width text keep the offsets right.
    terms = [TermSpec(1, "file sync"), TermSpec(2, "ＡＢＣ")]
    text = "ﬁle sync and abc and ｅｘｔｒａ ﬁle sync"
    found = _found(text, terms)
    assert found == [(1, "ﬁle sync", 0), (2, "abc", 13), (1, "ﬁle sync", 27)]


def test_wiki_page_text_is_title_then_body_and_the_title_counts() -> None:
    text = page_text("SSO rollout", "Body without the term.")
    assert text == "SSO rollout\n\nBody without the term."
    assert _found(text) == [(SSO, "SSO", 0)]
    assert page_text("Only a title", "   ") == "Only a title"
    assert issue_text("Subject", None) == "Subject"


def test_masking_keeps_the_length_and_masks_only_code_and_urls() -> None:
    text = "a `b` c https://x.io/d [e](f) g"
    masked = mask_code_and_urls(text)
    assert len(masked) == len(text)
    assert masked == f"a {MASK * 3} c {MASK * 14} [e]{MASK * 3} g"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("Intro\n\n```\nBilling Gateway\n```\n", True),
        ("Intro\n\n  ```\n  Billing Gateway\n  ```\n\nAfter", True),
        ("Intro\n\n   ```\n   Billing Gateway\n   ```\n\nAfter", True),
        ("- item\n\n    ```\n    Billing Gateway\n    ```\n\nAfter", True),
        ("- item\n    ```\n    Billing Gateway\n    ```\n", True),
        ("1. item\n\n   ```\n   Billing Gateway\n   ```\n", True),
        ("Intro\n\n ~~~\n Billing Gateway\n ~~~\n\nAfter", False),
        ("Intro\n\n   ~~~\n   Billing Gateway\n   ~~~\n\nAfter", False),
        ("- item\n\n    ~~~\n    Billing Gateway\n    ~~~\n\nAfter", False),
    ],
    ids=[
        "column 0",
        "backticks indented 2",
        "backticks indented 3",
        "backticks in a list item",
        "backticks in a tight list item",
        "backticks in an ordered list item",
        "tildes indented 1",
        "tildes indented 3",
        "tildes in a list item",
    ],
)
def test_indented_and_list_fences_are_masked_exactly_when_the_renderer_shows_code(text: str, code: bool) -> None:
    """The renderer's ``fenced_code`` opens a fence only at column 0.

    An indented or list item backtick fence still renders as code (a code
    span), and is masked; an indented tilde fence renders as plain text, so
    a term in it is a mention like any other.
    """
    from specivo.services.markdown_service import render_wiki_markdown

    rendered = str(render_wiki_markdown(text, project_key="ACME"))
    assert ("<code>Billing Gateway" in rendered) is code
    assert ("Billing Gateway" not in mask_code_and_urls(text)) is code


def test_folding_maps_each_character_back() -> None:
    folded = fold("Straße ＳＳＯ")
    assert folded.text == "strasse sso"
    assert folded.source_span(0, 7) == (0, 6)
    assert folded.source_span(8, 11) == (7, 10)


def test_a_term_two_concepts_claim_matches_neither() -> None:
    terms = [TermSpec(1, "Ledger"), TermSpec(2, "ledger"), TermSpec(3, "Billing")]
    compiled = compile_terms(terms)
    assert compiled.ambiguous == frozenset({"ledger"})
    assert _found("ledger and billing", terms) == [(3, "billing", 11)]


def test_a_term_that_matches_case_wins_a_tie_with_one_that_does_not() -> None:
    terms = [TermSpec(1, "ci"), TermSpec(2, "CI", match_case=True)]
    assert _found("CI and ci", terms) == [(2, "CI", 0), (1, "ci", 7)]


@pytest.mark.parametrize(
    "text",
    [
        "```x\n" * 40_000,  # fences that never close
        "~~~\n" * 40_000,
        "".join("`" * n + " a " for n in range(1, 600)),  # backtick runs of every length, none paired
        "`" * 200_000,
        "[a](" * 50_000,
        "- item\n\n    sso\n\n" * 10_000,
    ],
    ids=["open fences", "open tilde fences", "unpaired runs", "one long run", "open links", "lists"],
)
def test_adversarial_markdown_is_masked_in_linear_time(text: str) -> None:
    started = time.perf_counter()
    masked = mask_code_and_urls(text)
    elapsed = time.perf_counter() - started
    assert len(masked) == len(text)
    assert elapsed < 1.0, f"{len(text)} characters took {elapsed:.2f}s"


@pytest.mark.parametrize("words", [2, 4, 6])
def test_long_white_space_runs_between_term_words_stay_fast(words: int) -> None:
    # A near-miss of a multi-word term across long white space runs, in a text of 130,000 characters.
    term = " ".join(["alpha"] * words) + " omega"
    run = " \t" * 2_000
    text = (("alpha" + run) * words + "beta ") * 6
    text = (text * (130_000 // len(text) + 1))[:130_000]
    started = time.perf_counter()
    found = find_matches(text, compile_terms([TermSpec(1, term)]))
    elapsed = time.perf_counter() - started
    assert found == []
    assert elapsed < 1.0, f"{words} words over {len(text)} characters took {elapsed:.2f}s"


def test_a_term_still_matches_across_a_long_white_space_run_and_one_line_break() -> None:
    text = "use single" + " " * 500 + "\n\t sign-on here"
    start = text.index("single")
    assert _found(text, [TermSpec(SINGLE_SIGN_ON, "single sign-on")]) == [
        (SINGLE_SIGN_ON, text[start : text.index(" here")], start)
    ]


def test_no_terms_match_nothing() -> None:
    assert find_matches("anything at all", compile_terms([])) == []


def test_a_deep_prefix_chain_still_compiles() -> None:
    terms = [TermSpec(n, "a" * n) for n in range(2, 201)]
    assert _found("x " + "a" * 150 + " y", terms) == [(150, "a" * 150, 2)]


def _vocabulary(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    letters = "abcdefghijklmnopqrstuvwxyz"
    return list({"".join(rng.choices(letters, k=rng.randint(4, 14))) for _ in range(count * 2)})[:count]


@pytest.mark.parametrize("size", [12_000, 130_000])
def test_two_thousand_terms_over_a_long_text_stay_fast(size: int) -> None:
    words = _vocabulary(2_000, seed=7)
    terms = [TermSpec(i, w) for i, w in enumerate(words)]
    rng = random.Random(11)
    filler = ["lorem", "ipsum", "dolor", "amet", "`code`", "https://example.com/x", "เปิดใช้ระบบ"]
    text = " ".join(rng.choice(words) if rng.random() < 0.2 else rng.choice(filler) for _ in range(size // 5))[:size]
    compiled = compile_terms(terms)
    started = time.perf_counter()
    found = find_matches(text, compiled)
    elapsed = time.perf_counter() - started
    assert found and all(text[m.start : m.end] == words[m.concept_id] for m in found)
    assert elapsed < 1.0, f"{len(text)} characters took {elapsed:.2f}s"


def test_the_dry_run_prefilter_never_drops_a_text_the_matcher_would_match() -> None:
    from specivo.services.glossary_match_count import prefilter_needle

    assert prefilter_needle("Single  Sign-On") == ("sign-on", True)
    assert prefilter_needle("ＳＳＯ") == ("sso", True)
    assert prefilter_needle("ระบบลงชื่อเข้าใช้") == ("ระบบลงชื่อเข้าใช้", False)
    assert prefilter_needle("Straße") is None
    assert prefilter_needle("STRASSE") == ("strasse", True)  # SQL spells "ß" in the text "ss" first
