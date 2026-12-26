"""The HTTP mail source's header readers: the bearer secret and the envelope."""

from __future__ import annotations

import pytest

from specivo.models.inbound_mail import ENVELOPE_TO_MAX
from specivo.services.inbound_mail.sources.http import bearer_secret, envelope, inbound_path

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer abc-DEF_123", "abc-DEF_123"),
        ("bearer abc", "abc"),
        ("Bearer   abc  ", "abc"),
        ("Bearer", None),
        ("Bearer ", None),
        ("Bearer a b", None),
        ("Basic dXNlcjpwYXNz", None),
        ("abc", None),
        ("", None),
        (None, None),
        ("Bearer " + "x" * 1000, None),
    ],
)
def test_bearer_secret(header: str | None, expected: str | None) -> None:
    assert bearer_secret(header) == expected


def test_envelope_reads_repeated_and_comma_separated_recipients() -> None:
    sender, recipients = envelope("<>", ["a@example.com", " b@example.com , c@example.com ", "", " , "])
    assert sender == "<>"
    assert recipients == ["a@example.com", "b@example.com", "c@example.com"]


def test_envelope_without_headers() -> None:
    assert envelope(None, []) == (None, [])


def test_envelope_recipients_are_capped() -> None:
    _sender, recipients = envelope(None, [f"r{n}@example.com" for n in range(ENVELOPE_TO_MAX + 20)])
    assert len(recipients) == ENVELOPE_TO_MAX


def test_envelope_headers_are_read_as_utf8() -> None:
    # Starlette decodes header bytes as Latin-1; the MTA sent UTF-8.
    sent = "สมชาย@example.com".encode().decode("latin-1")
    assert envelope(sent, [sent]) == ("สมชาย@example.com", ["สมชาย@example.com"])
    # Bytes that are not UTF-8 stay as they were read.
    assert envelope("\xe9t\xe9@example.com", [])[0] == "\xe9t\xe9@example.com"


def test_inbound_path() -> None:
    assert inbound_path("t" * 43) == f"/api/v1/mail/inbound/{'t' * 43}/"
