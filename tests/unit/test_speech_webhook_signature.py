"""The speech webhook's signature and time checks, with fixed clocks, and the event parsing after them."""

from __future__ import annotations

import base64
import json

import pytest

from specivo.services.speech.webhook import (
    TOLERANCE_SECONDS,
    WebhookRejectedError,
    decode_secret,
    parse_event,
    signature,
    verify,
)

pytestmark = pytest.mark.unit

SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
OTHER = "whsec_" + base64.b64encode(b"fedcba9876543210fedcba9876543210").decode()
NOW = 1_798_000_000
EVENT_ID = "0193b300-aaaa-7bbb-8ccc-0123456789ab"
BODY = json.dumps({"type": "job.succeeded", "id": EVENT_ID, "data": {"job": {"id": "j1", "status": "succeeded"}}})


def _headers(*, secret: str = SECRET, stamp: int = NOW, body: bytes = BODY.encode(), event_id: str = EVENT_ID):
    return {
        "webhook-id": event_id,
        "webhook-timestamp": str(stamp),
        "webhook-signature": signature(secret, event_id, stamp, body),
    }


def _reason(headers: dict[str, str], body: bytes = BODY.encode(), now: float = NOW) -> str:
    with pytest.raises(WebhookRejectedError) as caught:
        verify(SECRET, headers, body, now)
    return caught.value.reason


def test_a_delivery_signed_with_the_secret_passes() -> None:
    assert verify(SECRET, _headers(), BODY.encode(), NOW) == EVENT_ID


def test_the_signature_matches_the_standard_webhooks_reference() -> None:
    """The service's documented check: HMAC-SHA256 over ``id.timestamp.body`` with the base64-decoded secret."""
    import hashlib
    import hmac

    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    expected = base64.b64encode(hmac.new(key, f"{EVENT_ID}.{NOW}.{BODY}".encode(), hashlib.sha256).digest()).decode()
    assert signature(SECRET, EVENT_ID, NOW, BODY.encode()) == f"v1,{expected}"


def test_during_a_rotation_either_of_two_signatures_passes() -> None:
    old = signature(OTHER, EVENT_ID, NOW, BODY.encode())
    new = signature(SECRET, EVENT_ID, NOW, BODY.encode())
    for both in (f"{old} {new}", f"{new} {old}"):
        headers = {**_headers(), "webhook-signature": both}
        assert verify(SECRET, headers, BODY.encode(), NOW) == EVENT_ID


@pytest.mark.parametrize(
    "change",
    [
        {"secret": OTHER},
        {"body": BODY.replace("succeeded", "failed").encode()},
        {"event_id": "0193b300-aaaa-7bbb-8ccc-0123456789ac"},
        {"stamp": NOW + 1},
    ],
    ids=["other-secret", "tampered-body", "other-id", "other-timestamp"],
)
def test_a_signature_over_anything_else_is_refused(change: dict) -> None:
    headers = _headers(**change)
    # The headers name the original id and time; only the signature was made over something else.
    headers["webhook-id"] = EVENT_ID
    headers["webhook-timestamp"] = str(NOW)
    assert _reason(headers) == "invalid_signature"


def test_a_signature_of_another_scheme_is_refused() -> None:
    value = _headers()["webhook-signature"].replace("v1,", "v2,")
    assert _reason({**_headers(), "webhook-signature": value}) == "invalid_signature"


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_a_missing_header_is_refused(missing: str) -> None:
    headers = _headers()
    headers[missing] = ""
    assert _reason(headers) == "missing_headers"


@pytest.mark.parametrize("stamp", ["-5", "1.5", "abc", "1" * 13, "\u00b2\u00b3\u00b9", "\u0661\u0662"])
def test_a_timestamp_that_is_not_unix_seconds_is_refused(stamp: str) -> None:
    assert _reason({**_headers(), "webhook-timestamp": stamp}) == "invalid_signature"


def test_an_id_with_characters_outside_the_rule_is_refused() -> None:
    assert _reason({**_headers(), "webhook-id": "../../x"}) == "invalid_signature"


@pytest.mark.parametrize("offset", [TOLERANCE_SECONDS + 1, -(TOLERANCE_SECONDS + 1), 3600, -86400])
def test_a_timestamp_outside_five_minutes_is_refused_even_when_signed(offset: int) -> None:
    headers = _headers(stamp=NOW + offset)
    assert _reason(headers) == "stale"


@pytest.mark.parametrize("offset", [0, TOLERANCE_SECONDS, -TOLERANCE_SECONDS, 59])
def test_a_timestamp_within_five_minutes_passes(offset: int) -> None:
    assert verify(SECRET, _headers(stamp=NOW + offset), BODY.encode(), NOW) == EVENT_ID


def test_a_secret_that_is_not_base64_is_a_value_error() -> None:
    with pytest.raises(ValueError, match="not a webhook secret"):
        decode_secret("whsec_***not base64***")
    with pytest.raises(ValueError, match="not a webhook secret"):
        decode_secret("whsec_")


def test_the_parsed_event_keeps_type_id_and_data() -> None:
    event = parse_event(EVENT_ID, BODY.encode())
    assert (event.event_type, event.event_id, event.source) == ("job.succeeded", EVENT_ID, "webhook")
    assert event.final_job_id() == "j1"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[1, 2]",
        json.dumps({"id": EVENT_ID, "data": {}}).encode(),
        json.dumps({"type": "job.succeeded", "id": "another-id", "data": {}}).encode(),
        json.dumps({"type": "job.succeeded", "id": EVENT_ID, "data": []}).encode(),
        json.dumps({"type": "x" * 65, "id": EVENT_ID}).encode(),
    ],
    ids=["not-json", "not-object", "no-type", "body-id-differs", "data-not-object", "type-too-long"],
)
def test_a_body_that_is_not_an_event_is_refused(body: bytes) -> None:
    with pytest.raises(WebhookRejectedError) as caught:
        parse_event(EVENT_ID, body)
    assert caught.value.reason == "invalid_payload"


def test_only_a_final_job_event_names_its_job_for_the_once_only_claim() -> None:
    running = json.dumps({"type": "job.succeeded", "id": EVENT_ID, "data": {"job": {"id": "j1", "status": "running"}}})
    assert parse_event(EVENT_ID, running.encode()).final_job_id() is None
    file_event = json.dumps({"type": "file.deleted", "id": EVENT_ID, "data": {"file": {"id": "f1"}}})
    assert parse_event(EVENT_ID, file_event.encode()).final_job_id() is None
    odd_id = json.dumps({"type": "job.failed", "id": EVENT_ID, "data": {"job": {"id": "a/b", "status": "failed"}}})
    assert parse_event(EVENT_ID, odd_id.encode()).final_job_id() is None
