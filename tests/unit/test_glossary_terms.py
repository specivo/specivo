"""Glossary terms as plain values: normalisation collisions, the length rule and the limits."""

from __future__ import annotations

import pytest

from specivo.core.exceptions import AppError
from specivo.services.glossary_terms import (
    CODE_INVALID_TERM,
    CODE_LIMIT,
    MAX_ACTIVE_TERMS_PER_PROJECT,
    MAX_TERMS_PER_CONCEPT,
    TERM_MAX,
    TermInput,
    check_concept_limit,
    check_project_limit,
    desired_terms,
    prepare_term,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "variant",
    [
        "SSO",
        "sso",
        "Sso",
        "\uff33\uff33\uff2f",  # full-width SSO
        "  SSO  ",
        "S\u200bSO",  # a zero-width space inside
    ],
)
def test_case_width_and_edge_space_collide(variant: str) -> None:
    assert prepare_term(variant).normalized == prepare_term("sso").normalized == "sso"


def test_inner_whitespace_collapses_but_words_stay_apart() -> None:
    assert prepare_term("OIDC \t  login").normalized == prepare_term("oidc login").normalized == "oidc login"
    assert prepare_term("OIDC login").normalized != prepare_term("OIDClogin").normalized


def test_the_text_as_written_is_kept_cleaned() -> None:
    term = prepare_term("  OIDC\u202e   login ", match_case=True)
    assert term == TermInput("OIDC login", "oidc login", True)


def test_a_thai_term_is_one_term_in_any_width_of_space_around_it() -> None:
    thai = prepare_term("การเข้าสู่ระบบ")
    assert thai.term == "การเข้าสู่ระบบ"
    assert thai.normalized == "การเข้าสู่ระบบ"
    assert prepare_term("\u3000การเข้าสู่ระบบ ").normalized == thai.normalized
    assert prepare_term("การเข้าสู่ระบบ").normalized != prepare_term("การเข้าระบบ").normalized


@pytest.mark.parametrize("value", ["", "   ", "x", "!!", "--", "A"])
def test_too_short_or_empty_terms_are_refused(value: str) -> None:
    with pytest.raises(AppError) as exc:
        prepare_term(value, field="name")
    assert exc.value.code == CODE_INVALID_TERM
    assert exc.value.status_code == 422
    assert exc.value.field == "name"


def test_two_characters_and_two_hundred_are_the_bounds() -> None:
    assert prepare_term("CI").normalized == "ci"
    assert len(prepare_term("x" * TERM_MAX).term) == TERM_MAX
    with pytest.raises(AppError) as exc:
        prepare_term("x" * (TERM_MAX + 1))
    assert exc.value.code == CODE_INVALID_TERM


def test_desired_terms_put_the_name_first_and_drop_repeats_in_any_case() -> None:
    name = prepare_term("Single sign-on")
    aliases = [prepare_term(v) for v in ("SSO", "sso", "single SIGN-ON", "OIDC login", "ＳＳＯ")]
    assert [t.term for t in desired_terms(name, aliases)] == ["Single sign-on", "SSO", "OIDC login"]


def test_the_concept_limit_counts_the_name_too() -> None:
    check_concept_limit(MAX_TERMS_PER_CONCEPT)
    with pytest.raises(AppError) as exc:
        check_concept_limit(MAX_TERMS_PER_CONCEPT + 1)
    assert exc.value.code == CODE_LIMIT and exc.value.status_code == 422
    assert exc.value.details == {"limit": MAX_TERMS_PER_CONCEPT, "count": MAX_TERMS_PER_CONCEPT + 1}


def test_the_project_limit_refuses_growth_only() -> None:
    check_project_limit(MAX_ACTIVE_TERMS_PER_PROJECT - 3, 3)
    with pytest.raises(AppError) as exc:
        check_project_limit(MAX_ACTIVE_TERMS_PER_PROJECT - 3, 4)
    assert exc.value.code == CODE_LIMIT
    # A project already past the limit may still shrink or rename.
    check_project_limit(MAX_ACTIVE_TERMS_PER_PROJECT + 10, 0)
    check_project_limit(MAX_ACTIVE_TERMS_PER_PROJECT + 10, -2)
