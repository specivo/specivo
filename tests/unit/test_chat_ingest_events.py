"""What a bot may send, without a database: the event shape, the text clean-up, the envelope, the codes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from specivo.api.v1.conversation_sources import _read_batch
from specivo.conversations.schemas.ingest import Cursor, MessageEvent
from specivo.conversations.services import connect_codes
from specivo.conversations.services.ingest import _clean, _parse
from specivo.core.exceptions import AppError

pytestmark = pytest.mark.unit

GOOD: dict[str, Any] = {
    "type": "message",
    "external_id": "41",
    "occurred_at": "2026-12-03T10:41:00+07:00",
    "sender": {"external_user_id": "501", "display_name": "Dana Wong"},
    "text": "The gate opens at nine.",
}


def test_a_message_has_defaults_and_keeps_its_offset() -> None:
    event = MessageEvent.model_validate(GOOD)
    assert (event.version, event.text_origin, event.reply_to_external_id) == (0, "typed", None)
    assert event.occurred_at.isoformat() == "2026-12-03T10:41:00+07:00"


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"type": "delete"}, "type"),
        ({"external_id": ""}, "external_id"),
        ({"external_id": 41}, "external_id"),
        ({"external_id": "a\u0000b"}, "external_id"),
        ({"external_id": "\ud800"}, "external_id"),
        ({"external_id": "x" * 201}, "external_id"),
        ({"version": -1}, "version"),
        ({"version": True}, "version"),
        ({"version": 2**63}, "version"),
        ({"occurred_at": "2026-12-03T10:41:00"}, "occurred_at"),
        ({"occurred_at": 1_796_000_000}, "occurred_at"),
        ({"occurred_at": "1796000000"}, "occurred_at"),
        ({"occurred_at": "-1796000000"}, "occurred_at"),
        ({"occurred_at": "yesterday"}, "occurred_at"),
        ({"sender": {"display_name": "Dana Wong"}}, "sender.external_user_id"),
        ({"text": None}, "text"),
        ({"text_origin": "shouted"}, "text_origin"),
        ({"attachments": []}, "attachments"),
    ],
)
def test_a_wrong_event_names_the_field_and_never_the_value(change: dict[str, Any], field: str) -> None:
    problems = _parse({**GOOD, **change, "text": change.get("text", "Secret words") if "text" in change else "Secret"})
    assert isinstance(problems, list)
    assert field in [p.field for p in problems]
    assert "Secret" not in json.dumps([p.model_dump() for p in problems])


@pytest.mark.parametrize("event", [None, 7, "message", [], {}])
def test_an_event_that_is_no_object_is_a_problem_not_an_error(event: Any) -> None:
    assert isinstance(_parse(event), list)


def test_text_loses_controls_and_bidi_marks_and_long_text_is_cut() -> None:
    assert _clean("Gate\u202e code\u0000  7731\u200b") == ("Gate code 7731", False)
    text, cut = _clean("a" * 10_001)
    assert (len(text), cut) == (10_000, True)
    assert _clean("a" * 10_000) == ("a" * 10_000, False)
    assert _clean("ประตูเปิดเก้าโมง") == ("ประตูเปิดเก้าโมง", False)


def test_a_cursor_holds_two_short_strings() -> None:
    assert Cursor.model_validate({"stream": "9" * 500}).backfill is None
    for bad in ({"stream": "9" * 501}, {"stream": 5}, {"other": "x"}, {"stream": "a\u0000"}):
        with pytest.raises(ValidationError):
            Cursor.model_validate(bad)


@pytest.mark.parametrize(
    ("raw", "status", "code"),
    [
        (b"{", 400, "invalid_json"),
        (b"\xff\xfe", 400, "invalid_json"),
        (b"[" * 100_000, 400, "invalid_json"),
        (b"[]", 400, "invalid_batch"),
        (b'{"events": {}}', 400, "invalid_batch"),
        (b'{"events": [], "mode": ["live"]}', 400, "invalid_batch"),
        (json.dumps({"events": [0] * 501}).encode(), 422, "too_many_events"),
    ],
)
def test_a_body_that_is_no_batch_is_refused_whole(raw: bytes, status: int, code: str) -> None:
    with pytest.raises(AppError) as refused:
        _read_batch(raw)
    assert (refused.value.status_code, refused.value.code) == (status, code)


def test_a_batch_may_hold_500_events_and_is_live_by_default() -> None:
    events, mode = _read_batch(json.dumps({"events": [0] * 500}).encode())
    assert (len(events), mode) == (500, "live")


def test_codes_are_random_and_read_however_they_are_typed() -> None:
    code = connect_codes._new_code()
    assert code != connect_codes._new_code()
    assert len(code.replace("-", "")) == 25
    assert connect_codes.hash_code(f" {code.lower().replace('-', ' ')} ") == connect_codes.hash_code(code)
    assert code not in connect_codes.hash_code(code)
