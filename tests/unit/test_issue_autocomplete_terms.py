"""How autocomplete reads typed text as a key: the project key and the number ranges it begins."""

from __future__ import annotations

import pytest

from specivo.services.issue_autocomplete import KeyTerm, number_ranges, parse_key_term


@pytest.mark.parametrize(
    ("text", "term"),
    [
        ("ACME-12", KeyTerm("ACME", "12")),
        ("acme-12", KeyTerm("ACME", "12")),
        ("ACME-", KeyTerm("ACME", "")),
        ("12", KeyTerm(None, "12")),
        ("acme", KeyTerm("ACME", "")),
        ("A1-7", KeyTerm("A1", "7")),
        ("a", None),
        ("%%", None),
        ("fix login", None),
        ("ACME-12x", None),
        ("-12", None),
        ("٠", None),
        ("٠٠", None),
        ("０", None),
        ("１２", None),
        ("ACME-０", None),
        ("ACME-٣", None),
    ],
)
def test_parse_key_term(text: str, term: KeyTerm | None) -> None:
    assert parse_key_term(text) == term


def test_number_ranges_cover_every_number_starting_with_the_digits() -> None:
    ranges = number_ranges("12")
    assert ranges[:3] == [(12, 12), (120, 129), (1200, 1299)]
    assert ranges[-1][1] <= 2**31 - 1
    for number in (12, 125, 1299, 12_345_678, 1_299_999_999):
        assert any(low <= number <= high for low, high in ranges)
    for number in (1, 13, 130, 2_000_000_000):
        assert not any(low <= number <= high for low, high in ranges)


def test_number_ranges_stop_at_the_column_maximum() -> None:
    assert number_ranges("2147483647") == [(2147483647, 2147483647)]
    assert number_ranges("3000000000") == []
    assert number_ranges("21474836") == [(21474836, 21474836), (214748360, 214748369), (2147483600, 2147483647)]


@pytest.mark.parametrize("digits", ["", "0", "012"])
def test_number_ranges_of_nothing_or_a_leading_zero(digits: str) -> None:
    assert number_ranges(digits) == []


@pytest.mark.parametrize("digits", ["٠", "٠٠", "０", "１２", "0" * 5000, "1" * 5000, "99999999999"])
def test_number_ranges_end_for_any_digits(digits: str) -> None:
    """Non-ASCII digits, a zero and numbers past the column never loop: they give no range."""
    assert number_ranges(digits) == []
