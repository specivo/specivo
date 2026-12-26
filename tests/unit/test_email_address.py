"""Addresses compared as mailboxes: ASCII case aside, never a Unicode look-alike (``specivo.core.email_address``)."""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import postgresql

from specivo.core.email_address import (
    ascii_lower,
    email_matches,
    email_taken_by,
    same_address,
    same_stored_address,
)
from specivo.models.user import User

pytestmark = pytest.mark.unit

KELVIN = "K"


def test_ascii_lower_changes_ascii_letters_only() -> None:
    assert ascii_lower(f"Kate.{KELVIN}İÜ@Example.COM") == f"kate.{KELVIN}İÜ@example.com"


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("Kate@Example.com", "kate@example.com", True),
        (f"{KELVIN}ate@example.com", "kate@example.com", False),
        ("İvan@example.com", "ivan@example.com", False),
        ("ſam@example.com", "sam@example.com", False),
        ("kate@Bücher.example", "kate@xn--bcher-kva.example", True),
    ],
    ids=["ascii-case", "kelvin-sign", "dotted-capital-i", "long-s", "idn-domain"],
)
def test_same_address(left: str, right: str, same: bool) -> None:
    assert same_address(left, right) is same


def test_email_matches_lower_cases_under_the_c_collation() -> None:
    """``lower()`` under a Unicode collation folds U+212A to "k"; under "C" it changes ASCII letters only."""
    clause = email_matches(User.email, "Kate@Example.com")
    sql = str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert sql == "lower(users.email COLLATE \"C\") = 'kate@example.com'"


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("Kate@Example.com", "kate@example.com", True),
        (f"{KELVIN}ate@example.com", "kate@example.com", False),
        ("kate@\uff45xample.com", "kate@example.com", False),
        ("kate@example.com.", "kate@example.com", False),
        ("kate@B\u00fccher.example", "kate@xn--bcher-kva.example", False),
    ],
    ids=["ascii-case", "kelvin-sign", "full-width-domain-letter", "trailing-dot", "idn-domain"],
)
def test_same_stored_address_allows_ascii_case_only(left: str, right: str, same: bool) -> None:
    assert same_stored_address(left, right) is same


def test_email_taken_by_uses_the_index_expression_on_both_sides() -> None:
    clause = email_taken_by(User.email, "\u0130van@example.com")
    sql = str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert sql == "lower(users.email) = lower('\u0130van@example.com')"
