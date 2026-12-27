"""What a bot may send, without a database: the event shape, the text clean-up, the envelope, the codes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from specivo.api.v1.conversation_sources import _read_batch
from specivo.conversations.models.passage import Passage
from specivo.conversations.schemas.ingest import AttachmentIn, Cursor, MessageEvent
from specivo.conversations.services import message_attachments, one_time_codes
from specivo.conversations.services.chat_text import clean_and_cut, one_line
from specivo.conversations.services.ingest import _parse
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
        ({"type": "sticker"}, "type"),
        ({"type": None}, "type"),
        ({"type": "delete"}, "occurred_at"),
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
        ({"files": []}, "files"),
        ({"attachments": [{"kind": "photo"}] * 21}, "attachments"),
        ({"attachments": [{"kind": "hologram"}]}, "attachments.0.kind"),
        ({"attachments": [{"kind": "voice", "duration_ms": -1}]}, "attachments.0.duration_ms"),
        ({"attachments": [{"kind": "voice", "content": "c2VjcmV0"}]}, "attachments.0.content"),
        ({"thread": {"title": "Berths"}}, "thread.external_id"),
        ({"thread": "7"}, "thread"),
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
    assert clean_and_cut("Gate\u202e code\u0000  7731\u200b") == ("Gate code 7731", False)
    text, cut = clean_and_cut("a" * 10_001)
    assert (len(text), cut) == (10_000, True)
    assert clean_and_cut("a" * 10_000) == ("a" * 10_000, False)
    assert clean_and_cut("ประตูเปิดเก้าโมง") == ("ประตูเปิดเก้าโมง", False)


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("Gate  one\r\nGate two\rGate three\u2028Gate four", "Gate one\nGate two\nGate three\nGate four"),
        ("\n\n  Plan:\n \t\n\u200b\n\n- north quay \n- south quay\n\n", "Plan:\n\n- north quay\n- south quay"),
        ("One\n\nTwo", "One\n\nTwo"),
        (" \r\n \u200b\n", ""),
    ],
)
def test_line_breaks_are_kept_and_empty_lines_become_one(sent: str, kept: str) -> None:
    assert clean_and_cut(sent) == (kept, False)
    assert clean_and_cut(kept) == (kept, False)  # sent again, it is the same text


def test_a_long_text_with_line_breaks_is_cut_without_a_loose_end() -> None:
    assert clean_and_cut("a" * 9_999 + "\n\nmore") == ("a" * 9_999, True)


def test_a_name_is_one_line_and_empty_ones_are_none() -> None:
    assert one_line("Night\n watch\u202e", 200) == "Night watch"
    assert one_line("a" * 300, 255) == "a" * 255
    assert one_line(" \u200b ", 255) is one_line(None, 255) is None


REACTION: dict[str, Any] = {
    "type": "reaction",
    "external_id": "41",
    "occurred_at": "2026-12-03T10:41:00+07:00",
    "sender": {"external_user_id": "501"},
    "emoji": "\U0001f44d\U0001f3fd",
    "action": "add",
}
MEMBER = {key: REACTION[key] for key in ("occurred_at", "sender")} | {"type": "member", "action": "joined"}


def test_the_other_events_are_read_by_their_type() -> None:
    for event in (REACTION, MEMBER, {"type": "delete", "external_id": "41"}):
        parsed = _parse(event)
        assert not isinstance(parsed, list), parsed
        assert parsed.type == event["type"]


@pytest.mark.parametrize(
    ("event", "field"),
    [
        ({"type": "delete"}, "external_id"),
        ({"type": "delete", "external_id": "41", "text": "Secret"}, "text"),
        ({**REACTION, "emoji": ""}, "emoji"),
        ({**REACTION, "emoji": "a b"}, "emoji"),
        ({**REACTION, "emoji": "\u0000"}, "emoji"),
        ({**REACTION, "emoji": "x" * 65}, "emoji"),
        ({**REACTION, "emoji": "\u202eabc"}, "emoji"),
        ({**REACTION, "emoji": "\u200b"}, "emoji"),
        ({**REACTION, "emoji": "\u200d"}, "emoji"),
        ({**REACTION, "action": "Secret"}, "action"),
        ({key: value for key, value in REACTION.items() if key != "sender"}, "sender"),
        ({**MEMBER, "action": "Secret"}, "action"),
        ({"type": "Secret"}, "type"),
    ],
)
def test_another_wrong_event_names_the_field_and_never_the_value(event: dict[str, Any], field: str) -> None:
    problems = _parse(event)
    assert isinstance(problems, list)
    assert field in [p.field for p in problems]
    assert "Secret" not in json.dumps([p.model_dump() for p in problems])


@pytest.mark.parametrize(
    "emoji",
    [
        "\u2764\ufe0f",
        "\U0001f469\u200d\U0001f680",  # joined
        "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",  # a flag spelled in tags
        "party_parrot",
    ],
)
def test_emoji_of_several_characters_and_names_are_taken(emoji: str) -> None:
    assert not isinstance(_parse({**REACTION, "emoji": emoji}), list)


def test_the_attachments_of_a_message_share_a_limit() -> None:
    sent = [AttachmentIn(kind="document", text="a" * 9_000)] * 4
    rows, cut = message_attachments._rows(Passage(kind="chat"), sent)
    assert ([len(r.text or "") for r in rows], cut) == ([9_000, 9_000, 9_000, 3_000], True)


def test_the_words_of_an_attachment_are_cleaned_like_a_message() -> None:
    sent = [
        AttachmentIn(kind="voice", filename="a\nb.ogg", text="Gate\u202e  code"),
        AttachmentIn(kind="document", text="a" * 10_001),
    ]
    rows, cut = message_attachments._rows(Passage(kind="chat"), sent)
    assert [(r.position, r.filename, r.text) for r in rows] == [(1, "a b.ogg", "Gate code"), (2, None, "a" * 10_000)]
    assert cut is True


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
    code = one_time_codes.new_code()
    assert code != one_time_codes.new_code()
    assert len(code.replace("-", "")) == 25
    assert one_time_codes.hash_code(f" {code.lower().replace('-', ' ')} ") == one_time_codes.hash_code(code)
    assert code not in one_time_codes.hash_code(code)
