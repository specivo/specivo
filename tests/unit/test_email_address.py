"""Addresses compared as mailboxes: ASCII case aside, never a Unicode look-alike (``specivo.core.email_address``)."""

from __future__ import annotations

import pytest
from sqlalchemy.dialects import postgresql

from specivo.core.email_address import (
    STORED_MAX,
    address_spellings,
    ascii_lower,
    email_lookup_key,
    email_matches,
    email_taken_by,
    readable_email,
    same_address,
    same_stored_address,
    stored_email,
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


@pytest.mark.parametrize(
    ("value", "stored"),
    [
        ("Kate@B\u00fccher.Example", "Kate@xn--bcher-kva.example"),
        ("Kate@XN--BCHER-KVA.example", "Kate@xn--bcher-kva.example"),
        ("kate@xn--bcher-kva.example", "kate@xn--bcher-kva.example"),
        ("Kate@Example.COM", "Kate@example.com"),
        (f"{KELVIN}ate@example.com", f"{KELVIN}ate@example.com"),
        ('"a@b"@b\u00fccher.example', '"a@b"@xn--bcher-kva.example'),
    ],
    ids=["u-label", "a-label-upper", "a-label", "ascii-case", "kelvin-local-kept", "quoted-local"],
)
def test_stored_email_writes_the_domain_in_a_labels_and_keeps_the_local_part(value: str, stored: str) -> None:
    assert stored_email(value) == stored


@pytest.mark.parametrize(
    "value",
    [
        "kate@\u2603.example",
        "kate@a\u200db.example",
        "kate@exa\u200bmple.com",
        "kate@ex\u00adample.com",
        "kate@\uff45xample.com",
        f"kate@exa{KELVIN}ple.com",
        "kate@B\u00dcCHER.example",
        "kate@example.com.",
        "no-address",
        "@example.com",
        "kate@",
    ],
    ids=[
        "symbol-domain",
        "zero-width-joiner",
        "zero-width-space",
        "soft-hyphen",
        "full-width-letter",
        "kelvin-in-domain",
        "non-ascii-upper-case",
        "trailing-dot",
        "no-at",
        "no-local",
        "no-domain",
    ],
)
def test_stored_email_is_none_unless_the_domain_is_written_as_idna_labels(value: str) -> None:
    """UTS #46 would map these onto another address; an IdP comparing strings could hand one out."""
    assert stored_email(value) is None


def test_stored_email_is_none_when_the_a_labels_do_not_fit_the_column() -> None:
    label = "\u65e5\u672c\u8a9e" * 5  # 15 characters, 29 in A-labels
    value = "k" * 160 + "@" + ".".join([label] * 5) + ".example"
    assert len(value) <= STORED_MAX
    assert stored_email(value) is None


def test_email_lookup_key_finds_either_idna_form() -> None:
    assert email_lookup_key(" Kate@B\u00fccher.example ") == email_lookup_key("KATE@xn--bcher-kva.example")
    assert email_lookup_key("Not An Address") == "not an address"


def test_address_spellings_add_the_u_label_form_only_for_a_labels() -> None:
    assert address_spellings("kate@xn--bcher-kva.example") == ("kate@xn--bcher-kva.example", "kate@b\u00fccher.example")
    assert address_spellings("kate@example.com") == ("kate@example.com",)
    assert address_spellings("kate@xn--zz.example") == ("kate@xn--zz.example",)


@pytest.mark.parametrize(
    ("stored", "display"),
    [
        ("Team+tag@xn--bcher-kva.example", "Team+tag@bücher.example"),
        ('"a@b"@xn--bcher-kva.example', '"a@b"@bücher.example'),
        ("user@xn--bcher-kva.xn--", "user@xn--bcher-kva.xn--"),
        ("user@xn--.example", "user@xn--.example"),
        ("Team@bücher.example", "Team@bücher.example"),
        ("Team@example.com", "Team@example.com"),
        ("@xn--bcher-kva.example", "@xn--bcher-kva.example"),
    ],
)
def test_readable_email_decodes_only_valid_domains(stored: str, display: str) -> None:
    assert readable_email(stored) == display
