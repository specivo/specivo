"""The parser of chat export files: what it takes, what it leaves out, and what it refuses before it reads on."""

from __future__ import annotations

import json
import tracemalloc
from datetime import UTC, datetime
from typing import Any

import pytest

from specivo.conversations import exports
from specivo.conversations.exports import ErrorCode, SkipCode, json_stream, telegram

pytestmark = pytest.mark.unit

START = 1_796_266_800  # 2026-12-03 03:00 UTC
SECRET = "the harbour gate code"


def entry(number: int, text: Any = "Hello", **fields: Any) -> dict[str, Any]:
    return {
        "id": number,
        "type": "message",
        "date": "2026-12-03T10:00:00",
        "date_unixtime": str(START + number),
        "from": "Dana Wong",
        "from_id": "user501",
        "text": text,
        **fields,
    }


def service(number: int, action: str = "invite_members", **fields: Any) -> dict[str, Any]:
    return {
        "id": number,
        "type": "service",
        "date_unixtime": str(START),
        "actor": "Dana Wong",
        "actor_id": "user501",
        "action": action,
        "text": "",
        **fields,
    }


def export(*messages: Any, **head: Any) -> bytes:
    body = {"name": "Harbour group", "type": "private_supergroup", "id": 2003004005, "messages": list(messages)}
    return json.dumps({**body, **head}, ensure_ascii=False, indent=1).encode()


def failure(content: bytes) -> tuple[ErrorCode, str | None]:
    result = exports.parse(content)
    assert result.messages == []
    assert result.report.error is not None
    assert result.report.error.message
    return result.report.error.code, result.report.error.path


def test_a_plain_message():
    result = exports.parse(export(entry(7)))
    [message] = result.messages
    assert result.report.chat_id == "-1002003004005"
    assert message.external_id == "7"
    assert message.sent_at == datetime.fromtimestamp(START + 7, UTC)
    assert (message.sender_id, message.sender_name) == ("501", "Dana Wong")
    assert (message.text, message.reply_to, message.topic_id, message.edited_at) == ("Hello", None, None, None)


def test_formatted_text_keeps_its_words_and_no_markup():
    text = [
        "See ",
        {"type": "bold", "text": "the plan"},
        " and ",
        {"type": "text_link", "text": "this page", "href": "https://example.com/x"},
        ".\n<b>As typed</b>",
    ]
    [message] = exports.parse(export(entry(1, text))).messages
    assert message.text == "See the plan and this page.\n<b>As typed</b>"


def test_answers_topics_and_edits():
    content = export(
        service(10, "topic_created", title="Deliveries"),
        entry(11, reply_to_message_id=10),
        entry(12, reply_to_message_id=11),
        entry(13, reply_to_message_id=12, reply_to_peer_id="channel9"),
        entry(14, reply_to_message_id=3, edited_unixtime=str(START + 900)),
    )
    found = {m.external_id: (m.reply_to, m.topic_id) for m in exports.parse(content).messages}
    assert found == {"11": (None, "10"), "12": ("11", "10"), "13": (None, None), "14": ("3", None)}
    assert exports.parse(content).messages[-1].edited_at == datetime.fromtimestamp(START + 900, UTC)


def test_what_is_no_message_is_counted():
    content = export(
        service(1),
        {"id": 2, "type": "unsupported"},
        entry(3, "", poll={"question": "When?"}),
        entry(4, from_id=None),
        entry(-999_999_990),
        entry(5, "", rich_message={"blocks": [{"type": "paragraph"}]}),
        entry(6),
    )
    report = exports.scan(content)
    assert report.error is None
    assert (report.entries, report.message_count) == (7, 1)
    assert dict(report.skipped) == {
        SkipCode.SERVICE: 1,
        SkipCode.UNSUPPORTED: 1,
        SkipCode.NO_TEXT: 1,
        SkipCode.RICH_TEXT: 1,
        SkipCode.NO_SENDER: 1,
        SkipCode.BEFORE_SUPERGROUP: 1,
    }


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"photo": "photos/1.jpg", "photo_file_size": 9}, ("photo", None, None, 9, None)),
        (
            {"file": "files/plan.pdf", "file_name": "Plan.pdf", "mime_type": "application/pdf", "file_size": 5},
            ("document", "Plan.pdf", "application/pdf", 5, None),
        ),
        (
            {"file": "voice/a.ogg", "media_type": "voice_message", "duration_seconds": 3},
            ("voice", "a.ogg", None, None, 3000),
        ),
        (
            {"file": "(File not included. Change data exporting settings to download.)", "media_type": "video_file"},
            ("video", None, None, None, None),
        ),
        ({"file": "x/y.bin", "file_size": -4, "duration_seconds": "9"}, ("document", "y.bin", None, None, None)),
    ],
)
def test_attachments_are_described(fields, expected):
    [message] = exports.parse(export(entry(1, "", **fields))).messages
    [file] = message.attachments
    assert (file.kind, file.filename, file.content_type, file.size, file.duration_ms) == expected


@pytest.mark.parametrize(
    ("from_id", "account"), [("user77", "77"), ("channel2003004005", "-1002003004005"), ("chat12", "-12")]
)
def test_accounts_have_the_ids_a_bot_sees(from_id, account):
    [message] = exports.parse(export(entry(1, from_id=from_id, **{"from": None}))).messages
    assert (message.sender_id, message.sender_name) == (account, None)


def test_the_report_names_people_and_the_range():
    content = export(entry(5), entry(2), entry(9, from_id="user8", **{"from": "Somchai"}), service(12))
    report = exports.scan(content, sample=2)
    assert {p.account_id: (p.name, p.messages) for p in report.people.values()} == {
        "501": ("Dana Wong", 2),
        "8": ("Somchai", 1),
    }
    assert (report.first_at, report.last_at) == tuple(datetime.fromtimestamp(START + n, UTC) for n in (2, 9))
    assert [m.external_id for m in report.sample] == ["5", "2"]
    assert list(report.ids) == [5, 2, 9]


def test_a_byte_order_mark_and_other_scripts():
    [message] = exports.parse(b"\xef\xbb\xbf" + export(entry(1, "สวัสดี 🚢"))).messages
    assert message.text == "สวัสดี 🚢"


def test_half_a_character_pair_can_be_stored():
    content = export(entry(1, "PLACE")).replace(b"PLACE", rb"a\ud83db")
    [message] = exports.parse(content).messages
    assert message.text == "a\ufffdb"
    message.text.encode()


def test_the_list_may_come_before_the_chat():
    body = {"messages": [entry(1)], "id": 5, "type": "public_channel"}
    assert exports.parse(json.dumps(body).encode()).report.chat_id == "-1000000000005"


@pytest.mark.parametrize("kind", ["personal_chat", "private_group", "bot_chat", "saved_messages"])
def test_chats_whose_messages_have_other_ids_for_a_bot(kind):
    assert failure(export(entry(1), type=kind)) == (ErrorCode.UNSUPPORTED_CHAT_TYPE, "type")


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", ErrorCode.BAD_JSON),
        (b"[]", ErrorCode.BAD_JSON),
        (b"<html>", ErrorCode.BAD_JSON),
        (b"{}", ErrorCode.NOT_AN_EXPORT),
        (b'{"messages": {}}', ErrorCode.NOT_AN_EXPORT),
        (b'{"messages": [], "messages": []}', ErrorCode.NOT_AN_EXPORT),
        (b'{"messages": []}', ErrorCode.NOT_AN_EXPORT),
        (b'{"about": "x", "chats": {"list": []}}', ErrorCode.SEVERAL_CHATS),
        (export(entry(1)) + b"x", ErrorCode.BAD_JSON),
        (export(entry(1))[:-20], ErrorCode.BAD_JSON),
        (export(entry(1)).replace(b"user501", b"us\xff501"), ErrorCode.BAD_ENCODING),
        (export(entry(1)).decode().encode("utf-16"), ErrorCode.BAD_ENCODING),
        (export(entry(1), id=True), ErrorCode.NOT_AN_EXPORT),
        (export(entry(1), type="something_new"), ErrorCode.NOT_AN_EXPORT),
        (b'{"messages": [{]}]}', ErrorCode.BAD_JSON),
        (b'{"messages": [1 2]}', ErrorCode.BAD_FIELD),
    ],
)
def test_files_that_are_no_export(content, code):
    assert failure(content)[0] == code


@pytest.mark.parametrize(
    ("bad", "place"),
    [
        ("text", "messages[1]"),
        (entry(2, id="2"), "messages[1].id"),
        (entry(2, 5), "messages[1].text"),
        (entry(2, ["a", {"type": "bold"}]), "messages[1].text[1]"),
        (entry(2, from_id="dana"), "messages[1].from_id"),
        (entry(2, date_unixtime="99999999999"), "messages[1].date_unixtime"),
        (entry(2, date_unixtime=5), "messages[1].date_unixtime"),
        (entry(2, reply_to_message_id="1"), "messages[1].reply_to_message_id"),
    ],
)
def test_a_wrong_field_is_named_by_its_place(bad, place):
    assert failure(export(entry(1), bad)) == (ErrorCode.BAD_FIELD, place)


def test_an_old_export_without_real_times():
    old = entry(1)
    del old["date_unixtime"]
    assert failure(export(old)) == (ErrorCode.NO_UNIX_TIME, "messages[0].date_unixtime")


def test_an_error_never_repeats_the_file():
    content = export(entry(1, {"x": SECRET}, **{"from": SECRET}))
    report = exports.scan(content)
    assert SECRET not in f"{report.error} {report.error and report.error.message}"
    with pytest.raises(exports.FatalExportError) as caught:
        list(exports.messages(content))
    assert SECRET not in f"{caught.value!r} {caught.value.__cause__!r} {caught.value.__context__!r}"


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


def test_too_many_bytes_are_not_read(monkeypatch):
    monkeypatch.setattr(telegram, "MAX_FILE_BYTES", 10)
    assert failure(b"not json at all") == (ErrorCode.TOO_LARGE, None)


def test_too_many_messages(monkeypatch):
    monkeypatch.setattr(telegram, "MAX_MESSAGES", 2)
    assert failure(export(entry(1), service(2), entry(3)))[0] == ErrorCode.TOO_MANY_MESSAGES
    assert exports.scan(export(entry(1), service(2))).error is None


@pytest.mark.parametrize("where", ["message", "head"])
def test_deep_nesting_is_found_before_it_is_decoded(monkeypatch, where):
    deep = b"[" * 200_000 + b"]" * 200_000
    content = export(entry(1, "DEEP")) if where == "message" else export(entry(1), extra="DEEP")
    decoded: list[int] = []
    real = json.loads
    monkeypatch.setattr(json_stream.json, "loads", lambda s: decoded.append(len(s)) or real(s))
    assert failure(content.replace(b'"DEEP"', deep))[0] == ErrorCode.TOO_DEEP
    assert max(decoded, default=0) < 1000


def test_a_long_string_and_a_large_message_are_not_decoded():
    assert failure(export(entry(1, "a" * (json_stream.MAX_STRING_BYTES + 1)))) == (ErrorCode.TOO_LONG, "messages[0]")
    pieces = [{"type": "bold", "text": "a" * 1000}] * 1100
    assert failure(export(entry(1, pieces))) == (ErrorCode.TOO_LONG, "messages[0]")


def test_memory_follows_the_largest_message_not_the_file():
    content = export(*(entry(n, f"Message {n} " + "x" * 400) for n in range(1, 8001)))
    tracemalloc.start()
    try:
        count = sum(1 for _ in exports.messages(content))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert count == 8000
    assert peak < len(content) / 5


def test_quotes_and_brackets_inside_words_end_nothing():
    words = 'a "quoted" ]} \\ {[ b\\\\'
    [message] = exports.parse(export(entry(1, words), other={"k": ["]}", {"z": '"'}]})).messages
    assert message.text == words
