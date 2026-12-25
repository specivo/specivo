"""Reply token format, authentication outcomes, and mail addressing."""

import base64
import random
from datetime import UTC, datetime, timedelta

import pytest

from specivo.core.mail_reply_token import (
    ReplyTokenKeys,
    ReplyTokenPayload,
    Verdict,
    address_for,
    find_tokens,
    issue,
    parse,
    validate_template,
    verify,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 15, 15, tzinfo=UTC)
KEYS = ReplyTokenKeys("example-secret-for-reply-token-tests")
EPOCH = 17


@pytest.fixture
def token() -> str:
    value = issue(42, 71, 0, EPOCH, NOW, KEYS)
    assert value is not None
    return value


def test_expiry_boundaries(token: str) -> None:
    assert parse(token) == ReplyTokenPayload(42, 71, 0, 226)
    assert verify(token.upper(), EPOCH, NOW, 90, KEYS) == Verdict.OK
    assert verify(token, EPOCH, NOW + timedelta(days=90), 90, KEYS) == Verdict.OK
    assert verify(token, EPOCH, NOW + timedelta(days=91), 90, KEYS) == Verdict.EXPIRED
    assert verify(token, EPOCH, NOW + timedelta(days=1000), 0, KEYS) == Verdict.OK
    assert verify(token, EPOCH, NOW - timedelta(days=1), 0, KEYS) == Verdict.OK
    assert verify(token, EPOCH, NOW - timedelta(days=2), 0, KEYS) == "future"
    assert verify(token, EPOCH + 1, NOW + timedelta(days=91), 90, KEYS) == Verdict.BAD_MAC


def test_key_rotation(token: str) -> None:
    deadline = NOW + timedelta(hours=5)
    keys = ReplyTokenKeys(KEYS.secret_key, 2, deadline)
    assert verify(token, EPOCH, deadline - timedelta(seconds=1), 90, keys) == Verdict.OK
    assert verify(token, EPOCH, deadline, 90, keys) == Verdict.BAD_MAC
    active = issue(42, 71, 0, EPOCH, NOW, keys)
    assert verify(active, EPOCH, deadline, 90, keys) == Verdict.OK
    assert verify(active, EPOCH, NOW, 90, KEYS) == Verdict.BAD_MAC
    assert verify(token, EPOCH, NOW, 90, ReplyTokenKeys(KEYS.secret_key, 3, deadline)) == Verdict.BAD_MAC


def _encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode().lower().rstrip("=")


def test_every_payload_and_mac_bit_is_authenticated(token: str) -> None:
    raw = base64.b32decode(token.upper() + "===")
    for index in range(len(raw)):
        for bit in range(8):
            flipped = bytearray(raw)
            flipped[index] ^= 1 << bit
            expected = Verdict.MALFORMED if index < 2 else Verdict.BAD_MAC
            assert verify(_encode(flipped), EPOCH, NOW, 90, KEYS) == expected
    # Base32 has one unused bit. A different encoding of the same bytes is invalid.
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    noncanonical = token[:-1] + alphabet[alphabet.index(token[-1]) + 1]
    assert verify(noncanonical, EPOCH, NOW, 90, KEYS) == Verdict.MALFORMED


@pytest.mark.parametrize("value", [None, b"a" * 45, 37, "", "a" * 46, "é" * 45, "!" * 45, "a" * 10000])
def test_malformed_input(value: object) -> None:
    assert parse(value) is None
    assert verify(value, EPOCH, NOW, 90, KEYS) == Verdict.MALFORMED


@pytest.mark.parametrize(
    "template",
    [
        "a" * 20 + "{token}@example.com",
        "{token}{token}@example.com",
        "notify.{other}@example.com",
        "reply@{token}.example.com",
        "reply@example.com",
        "notify@example.com\n",
        "notify..{token}@example.com",
        "notify <{token}@example.com>",
        "{token}@-example.com",
        "{token}@K.example.com",
        "{token}@example.com,notify@example.org",
    ],
)
def test_invalid_templates(template: str) -> None:
    assert not validate_template(template)


@pytest.mark.parametrize(
    "template", ["notify+{token}@example.com", "reply-{token}@example.org", "{token}@reply.example.com"]
)
def test_find_tokens(template: str, token: str) -> None:
    address = address_for(token, template)
    assert address is not None
    _, domain = address.split("@")
    other = issue(42, 84, 0, EPOCH, NOW, KEYS)
    assert other is not None
    references = f"<thread@{domain}>\r\n <specivo-reply.{other.upper()}@{domain}> <specivo-reply.{token}@{domain}>"
    assert find_tokens([address.upper(), address], references, template) == [(token, "address"), (other, "references")]
    assert (
        find_tokens([address + ".invalid", f"<{address}>"], f"prefix<specivo-reply.{token}@{domain}>", template) == []
    )
    assert find_tokens([], f"<specivo-reply.{token}@-example.com>", template) == []


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [("", ""), ("<a@x>", ""), ("<a@x>,", ""), ("(x)", ""), ("", "<a@x>"), ("", "(comment)"), ("", ",<a@x>")],
    ids=["alone", "adjacent", "comma", "comment", "joined-headers", "trailing-comment", "trailing-comma"],
)
def test_reference_msg_id_boundaries(token: str, prefix: str, suffix: str) -> None:
    references = f"{prefix}<specivo-reply.{token}@example.org>{suffix}"
    assert find_tokens([], references, "reply+{token}@example.org") == [(token, "references")]


def test_empty_template_and_invalid_token(token: str) -> None:
    assert not validate_template("")
    assert address_for("invalid", "{token}@example.com") is None
    assert address_for(token, "reply@example.com") is None


@pytest.mark.parametrize("ttl", [True, False, -1])
def test_invalid_ttl_verdict(token: str, ttl: int) -> None:
    assert verify(token, EPOCH, NOW, ttl, KEYS) == Verdict.MALFORMED


def test_verify_rejects_naive_clock_and_generation_zero(token: str) -> None:
    assert verify(token, EPOCH, NOW.replace(tzinfo=None), 90, KEYS) == Verdict.MALFORMED
    assert verify(token, EPOCH, NOW, 90, ReplyTokenKeys(KEYS.secret_key, 0)) == Verdict.MALFORMED


def test_generation_one_has_no_previous_generation(token: str) -> None:
    keys = ReplyTokenKeys(KEYS.secret_key, 1, NOW + timedelta(hours=5))
    assert keys.verification_generations(NOW) == (1,)
    assert verify(token, EPOCH, NOW, 90, keys) == Verdict.OK


def test_randomized_payload_round_trip_and_address_size() -> None:
    rng = random.Random(901)
    for _ in range(150):
        user_id, issue_id, journal_id, epoch = [rng.randrange(2**32) for _ in range(4)]
        token = issue(user_id, issue_id, journal_id, epoch, NOW, KEYS)
        assert token is not None and len(token) == 45
        assert parse(token) == ReplyTokenPayload(user_id, issue_id, journal_id, 226)
        assert verify(token, epoch, NOW, 90, KEYS) == Verdict.OK

        prefix = "a" * rng.randrange(20)
        template = f"{prefix}{{token}}@example.com"
        address = address_for(token, template)
        assert address is not None
        assert len(address.split("@")[0].encode("ascii")) <= 64
        assert find_tokens([address], "", template) == [(token, "address")]
