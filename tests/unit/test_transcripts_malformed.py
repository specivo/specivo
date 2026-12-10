"""Transcript parsers: malformed input, with the exact code and line or path of each report.

Pure logic, no database.
"""

from __future__ import annotations

import codecs

import pytest

from specivo.conversations.transcripts import ParseResult, parse

pytestmark = pytest.mark.unit


def _vtt(*cues: str) -> bytes:
    return ("WEBVTT\n\n" + "\n\n".join(cues) + "\n").encode()


def _rows(result: ParseResult) -> list[tuple[object, ...]]:
    return [(p.speaker, p.start_ms, p.end_ms, p.text) for p in result.passages]


def _warnings(result: ParseResult) -> list[tuple[int | None, str]]:
    return [(w.line, w.code) for w in result.warnings if w.code != "no_speaker"]


def _errors(result: ParseResult) -> list[tuple[int | None, str, str | None]]:
    return [(e.line, e.code, e.path) for e in result.errors]


# --- Timestamps -------------------------------------------------------------


@pytest.mark.parametrize(
    ("timing", "start", "end"),
    [
        ("00:01.000 --> 00:02.500", 1000, 2500),
        ("01:02:03.004 --> 01:02:04.000", 3723004, 3724000),
        ("123:00:00.000 --> 123:00:01.000", 442800000, 442801000),
        ("00:00:01,250 --> 00:00:02,5", 1250, 2500),
        ("00:00:01 --> 00:00:02", 1000, 2000),
        ("75:00.000 --> 75:01.000", 4500000, 4501000),
        ("00:00:01.000-->00:00:02.000", 1000, 2000),
    ],
)
def test_timestamp_notations(timing: str, start: int, end: int) -> None:
    result = parse(_vtt(f"{timing}\nhi"), "x.vtt")

    assert _rows(result) == [(None, start, end, "hi")]
    assert _warnings(result) == []


def test_broken_timing_line_keeps_the_other_cues() -> None:
    content = _vtt(
        "00:00:01.000 --> 00:00:02.000\nFirst",
        "00:00:0X.000 --> 00:00:04.000\nBroken",
        "00:00:05.000 --> 00:00:06.000\nThird",
    )

    result = parse(content, "x.vtt")

    assert result.ok
    assert _rows(result) == [(None, 1000, 2000, "First"), (None, None, None, "Broken"), (None, 5000, 6000, "Third")]
    assert _warnings(result) == [(6, "bad_timestamp")]


@pytest.mark.parametrize(
    ("timing", "expected", "message_part"),
    [
        ("00:00:05.000 00:00:08.000", (None, None), "Unreadable timing line"),
        ("-00:00:01.000 --> 00:00:02.000", (None, None), "Unreadable timing line"),
        ("00:61:00.000 --> 01:00:00.000", (None, None), "Unreadable timing line"),
        ("00:00:01.000 --> 00:00:99.000", (1000, None), "end time"),
        ("00:00:01.000 -->", (1000, None), "end time"),
        ("9999999:00:00.000 --> 9999999:00:01.000", (None, None), "Unreadable timing line"),
        ("00:00:01.000 --> ๐๐:๐๐:๐๒.๐๐๐", (1000, None), "end time"),
    ],
)
def test_bad_timing_values(timing: str, expected: tuple[int | None, int | None], message_part: str) -> None:
    result = parse(_vtt(f"{timing}\nhi"), "x.vtt")

    assert [(p.start_ms, p.end_ms) for p in result.passages] == [expected]
    assert _warnings(result) == [(3, "bad_timestamp")]
    assert message_part in result.warnings[0].message


def test_end_before_start_drops_both_times() -> None:
    result = parse(_vtt("00:00:05.000 --> 00:00:04.000\nhi"), "x.vtt")

    assert _rows(result) == [(None, None, None, "hi")]
    # Reported on the timing line.
    assert _warnings(result) == [(3, "bad_timestamp")]
    assert result.warnings[0].message == "The end is before the start; the cue is kept without times."


def test_json_end_before_start_drops_both_times() -> None:
    result = parse(b'{"passages": [{"text": "a", "start_ms": 10, "end_ms": 5}]}', "a.json")

    assert _rows(result) == [(None, None, None, "a")]
    assert [(w.code, w.path) for w in result.warnings if w.code != "no_speaker"] == [("bad_timestamp", "$.passages[0]")]


def test_block_without_timing_line() -> None:
    result = parse(_vtt("00:00:01.000 --> 00:00:02.000\nOne", "stray text"), "x.vtt")

    assert _rows(result) == [(None, 1000, 2000, "One"), (None, None, None, "stray text")]
    assert _warnings(result) == [(6, "bad_timestamp")]


def test_overlap_and_out_of_order_are_kept_in_file_order() -> None:
    content = _vtt(
        "00:00:01.000 --> 00:00:05.000\nA",
        "00:00:04.000 --> 00:00:06.000\nB",
        "00:00:02.000 --> 00:00:03.000\nC",
        "00:00:07.000 --> 00:00:08.000\nD",
    )

    result = parse(content, "x.vtt")

    assert [p.text for p in result.passages] == ["A", "B", "C", "D"]
    assert [p.position for p in result.passages] == [1, 2, 3, 4]
    assert _warnings(result) == [(7, "overlap"), (10, "out_of_order")]


def test_touching_cues_do_not_overlap() -> None:
    result = parse(_vtt("00:00:01.000 --> 00:00:02.000\nA", "00:00:02.000 --> 00:00:03.000\nB"), "x.vtt")

    assert _warnings(result) == []


def test_srt_index_with_broken_timing() -> None:
    content = b"1\n00:00:01,000 --> 00:00:02,000\nOne\n\n2\n00:00:03;000 --> 00:00:04,000\nTwo\n"

    result = parse(content, "x.srt")

    assert _rows(result) == [(None, 1000, 2000, "One"), (None, None, None, "Two")]
    assert _warnings(result) == [(6, "bad_timestamp")]


def test_plain_bad_time_keeps_the_passage() -> None:
    result = parse(b"[00:99:00] Alex: hi\n(1:02) Priya: yes\n", "a.txt")

    assert _rows(result) == [("Alex", None, None, "hi"), ("Priya", 62000, None, "yes")]
    assert _warnings(result) == [(1, "bad_timestamp")]


def test_plain_score_like_line_is_text_not_a_time() -> None:
    result = parse(b"Alex: the score was\n2:1\n", "a.txt")

    assert _rows(result) == [("Alex", None, None, "the score was 2:1")]
    assert result.warnings == ()


def test_plain_time_without_a_name_is_text() -> None:
    result = parse(b"Alex: we start\n10:30 is when the call begins\n", "a.txt")

    assert _rows(result) == [("Alex", None, None, "we start 10:30 is when the call begins")]


# --- Speakers ----------------------------------------------------------------


def test_voice_label_over_the_limit_is_cut() -> None:
    label = "N" * 250

    result = parse(_vtt(f"00:00:01.000 --> 00:00:02.000\n<v {label}>hi</v>"), "x.vtt")

    assert result.passages[0].speaker == "N" * 200
    assert _warnings(result) == [(4, "speaker_truncated")]


def test_json_speaker_over_the_limit_is_cut_with_path() -> None:
    content = ('{"segments": [{"start": 0, "end": 1, "text": "hi", "speaker": "' + "S" * 201 + '"}]}').encode()

    result = parse(content, "a.json")

    assert result.passages[0].speaker == "S" * 200
    assert [(w.code, w.path) for w in result.warnings] == [("speaker_truncated", "$.segments[0]")]


def test_speaker_labels_are_kept_as_given() -> None:
    content = _vtt(
        "00:00:01.000 --> 00:00:02.000\n<v  alex   KIM >hi</v>",
        "00:00:03.000 --> 00:00:04.000\n<v Alex Kim>yo</v>",
    )

    result = parse(content, "x.vtt")

    assert [s.label for s in result.speakers] == ["alex KIM", "Alex Kim"]


# --- Markup and clean-up -------------------------------------------------------


def test_markup_settings_and_blocks() -> None:
    content = (
        "WEBVTT - title\n\nSTYLE\n::cue { color: red; }\n\nNOTE a comment\n\nREGION\nid:r1\n\n"
        "c1\n00:00:01.000 --> 00:00:02.000 align:start position:10% region:r1\n"
        "<b>Bold</b> <u>under</u> <c.yellow.bg_blue>col</c> "
        "<lang th>ไทย</lang> <ruby>X<rt>x</rt></ruby> &amp; &lt;i&gt;\n"
    ).encode()

    result = parse(content, "x.vtt")

    assert _rows(result) == [(None, 1000, 2000, "Bold under col ไทย Xx & <i>")]
    assert _warnings(result) == [(13, "markup_stripped")]
    assert result.warnings[0].message == "12 formatting tags were removed from cue text."


@pytest.mark.parametrize(
    ("cue", "text"),
    [
        ("hello <<<<<<<<<i>i>i>i>i>i>i>i>i> world", "hello i> world"),
        ("<<i>i>x", "x"),
        ("a<i/>b <b.x/>c", "ab c"),
    ],
)
def test_nested_and_self_closing_vtt_tags_leave_no_markup(cue: str, text: str) -> None:
    result = parse(_vtt(f"00:00:01.000 --> 00:00:02.000\n{cue}"), "x.vtt")

    assert result.passages[0].text == text


def test_srt_strike_and_self_closing_tags() -> None:
    result = parse(b"1\n00:00:01,000 --> 00:00:02,000\n<s>old</s> new<i/>\n", "x.srt")

    assert result.passages[0].text == "old new"
    assert [(w.line, w.code) for w in result.warnings][0] == (3, "markup_stripped")


def test_unknown_tags_are_text_not_markup() -> None:
    result = parse(_vtt("00:00:01.000 --> 00:00:02.000\n<iframe src=x> <br> <img onerror=a>"), "x.vtt")

    assert result.passages[0].text == "<iframe src=x> <br> <img onerror=a>"
    assert _warnings(result) == []


def test_control_and_bidi_characters_are_removed() -> None:
    text = "a\x07b‮c⁦d﻿e\x1b[31m f\tg"

    result = parse(f"Alex: {text}".encode(), "a.txt")

    assert result.passages[0].text == "abcde[31m f g"


def test_empty_and_duplicate_cues_are_skipped() -> None:
    content = _vtt(
        "00:00:01.000 --> 00:00:02.000\n<i></i>",
        "00:00:03.000 --> 00:00:04.000\nSame",
        "00:00:03.000 --> 00:00:04.000\nSame",
        "00:00:05.000 --> 00:00:06.000\nSame",
    )

    result = parse(content, "x.vtt")

    assert _rows(result) == [(None, 3000, 4000, "Same"), (None, 5000, 6000, "Same")]
    assert _warnings(result) == [(4, "markup_stripped"), (4, "empty_cue"), (10, "duplicate_cue")]


def test_zoom_caption_header_without_text_at_the_end() -> None:
    result = parse(b"[Alex Kim] 00:00:01\nhi\n[Priya Nair] 00:00:02\n", "a.txt")

    assert _rows(result) == [("Alex Kim", 1000, None, "hi")]
    assert [(w.line, w.code) for w in result.warnings] == [(None, "empty_cue")]


# --- Encodings and line endings ------------------------------------------------

THAI_VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v สมชาย>สวัสดีครับ</v>\n"


@pytest.mark.parametrize(
    "content",
    [
        THAI_VTT.encode("utf-8"),
        codecs.BOM_UTF8 + THAI_VTT.encode("utf-8"),
        THAI_VTT.encode("utf-16"),
        codecs.BOM_UTF16_LE + THAI_VTT.encode("utf-16-le"),
        codecs.BOM_UTF16_BE + THAI_VTT.encode("utf-16-be"),
        THAI_VTT.replace("\n", "\r\n").encode(),
        THAI_VTT.replace("\n", "\r").encode(),
    ],
    ids=["utf8", "utf8-bom", "utf16", "utf16-le", "utf16-be", "crlf", "cr"],
)
def test_encodings_and_line_endings(content: bytes) -> None:
    result = parse(content, "x.vtt")

    assert _rows(result) == [("สมชาย", 1000, 2000, "สวัสดีครับ")]
    assert result.passages[0].line == 4


def test_invalid_utf8_reports_the_line() -> None:
    result = parse(b"Alex: one\nPriya: two \xff\xfe\n", "a.txt")

    assert _errors(result) == [(2, "bad_encoding", None)]
    assert result.passages == ()


def test_invalid_utf8_line_counts_lone_cr() -> None:
    result = parse(b"a\rb\r\nc\r\xff\n", "a.txt")

    assert _errors(result) == [(4, "bad_encoding", None)]


def test_double_bom_is_still_detected() -> None:
    result = parse(codecs.BOM_UTF8 * 2 + b"WEBVTT\n\n00:01.000 --> 00:02.000\nhi\n")

    assert result.format == "vtt"
    assert _rows(result) == [(None, 1000, 2000, "hi")]


def test_utf16_without_bom_is_bad_encoding() -> None:
    result = parse("Alex: hello there".encode("utf-16-le"), "a.txt")

    assert _errors(result) == [(None, "bad_encoding", None)]


def test_utf32_is_bad_encoding() -> None:
    result = parse("Alex: hi".encode("utf-32"), "a.txt")

    assert [e.code for e in result.errors] == ["bad_encoding"]


def test_broken_utf16_is_bad_encoding() -> None:
    result = parse(codecs.BOM_UTF16_LE + b"\x00\xd8\x41", "a.txt")

    assert [e.code for e in result.errors] == ["bad_encoding"]


def test_png_renamed_to_vtt_is_not_text() -> None:
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10\x08\x06\x00\x00\x00"

    result = parse(png, "meeting.vtt")

    assert _errors(result) == [(None, "not_text", None)]


def test_mostly_control_characters_is_not_text() -> None:
    result = parse(bytes(range(1, 32)) * 10, "a.txt")

    assert [e.code for e in result.errors] == ["not_text"]


@pytest.mark.parametrize(
    ("content", "filename"),
    [(b"", "a.vtt"), (b"WEBVTT\n", "a.vtt"), (b"WEBVTT\nKind: captions\n\nNOTE only\n", "a.vtt"), (b"  \n\n", "a.txt")],
)
def test_nothing_to_import_is_no_passages(content: bytes, filename: str) -> None:
    result = parse(content, filename)

    assert _errors(result) == [(None, "no_passages", None)]
    assert result.format is not None


# --- JSON --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "line"),
    [(b'{"segments": [}', 1), (b'{\n"segments": [\n{"text": "a",}\n]}', 3), (b'{"segments": NaN}', None)],
)
def test_invalid_json(content: bytes, line: int | None) -> None:
    result = parse(content, "a.json")

    assert _errors(result) == [(line, "invalid_json", None)]


@pytest.mark.parametrize(
    ("content", "path"),
    [
        (b"[1, 2]", "$"),
        (b"{}", "$.segments"),
        (b'{"segments": {"start": 1}}', "$.segments"),
        (b'{"segments": [1]}', "$.segments[0]"),
        (b'{"segments": [{"start": 0, "end": 1}]}', "$.segments[0].text"),
        (b'{"segments": [{"start": 0, "end": 1, "text": 5}]}', "$.segments[0].text"),
        (b'{"segments": [{"start": "1.5", "end": 2, "text": "a"}]}', "$.segments[0].start"),
        (b'{"segments": [{"start": 0, "end": true, "text": "a"}]}', "$.segments[0].end"),
        (b'{"segments": [{"start": 0, "end": 1, "text": "a", "speaker": 1}]}', "$.segments[0].speaker"),
        (b'{"passages": [{"text": "a", "start_ms": 1.5}]}', "$.passages[0].start_ms"),
        (b'{"passages": [{"text": "a", "end_ms": "100"}]}', "$.passages[0].end_ms"),
        (b'{"passages": [{"speaker": ["x"], "text": "a"}]}', "$.passages[0].speaker"),
        (b'{"passages": [{"text": "a"}], "version": 2}', "$.version"),
        (b'{"passages": [{"text": "a"}], "format": "other"}', "$.format"),
    ],
)
def test_invalid_structure_reports_the_path(content: bytes, path: str) -> None:
    result = parse(content, "a.json")

    assert _errors(result) == [(None, "invalid_structure", path)]
    assert result.passages == ()


def test_every_broken_segment_is_reported() -> None:
    content = b'{"segments": [{"text": 1, "start": 0, "end": 1}, {"text": "ok", "start": 0, "end": 1}, 7]}'

    result = parse(content, "a.json")

    assert [e.path for e in result.errors] == ["$.segments[0].text", "$.segments[2]"]


def test_json_time_values_out_of_range_are_bad_timestamp() -> None:
    content = b'{"segments": [{"start": -1, "end": 1e12, "text": "a"}, {"text": "b"}]}'

    result = parse(content, "a.json")

    assert _rows(result) == [(None, None, None, "a"), (None, None, None, "b")]
    assert [(w.code, w.path) for w in result.warnings if w.code != "no_speaker"] == [
        ("bad_timestamp", "$.segments[0].start"),
        ("bad_timestamp", "$.segments[0].end"),
        ("bad_timestamp", "$.segments[1].start"),
        ("bad_timestamp", "$.segments[1].end"),
    ]


@pytest.mark.parametrize("start", [b"1e306", b"1" + b"0" * 400, b"2147484", b"-0.001"])
def test_whisper_huge_or_negative_seconds_are_bad_timestamp(start: bytes) -> None:
    result = parse(b'{"segments": [{"start": ' + start + b', "end": 1, "text": "x"}]}', "a.json")

    assert _rows(result) == [(None, None, 1000, "x")]
    assert [(w.code, w.path) for w in result.warnings if w.code != "no_speaker"] == [
        ("bad_timestamp", "$.segments[0].start")
    ]


def test_largest_whisper_time_is_kept() -> None:
    result = parse(b'{"segments": [{"start": 0, "end": 2147483.647, "text": "x"}]}', "a.json")

    assert _rows(result) == [(None, 0, 2147483647, "x")]


def test_canonical_version_must_be_the_integer_one() -> None:
    result = parse(b'{"version": 1.0, "passages": [{"text": "a"}]}', "a.json")

    assert _errors(result) == [(None, "invalid_structure", "$.version")]


def test_lone_surrogates_and_invisible_characters_are_removed() -> None:
    content = b'{"passages": [{"text": "hi \\ud800 there\\u200b\\u2060", "speaker": "A\\udfff"}]}'

    result = parse(content, "a.json")

    assert _rows(result) == [("A", None, None, "hi there")]


def test_only_invisible_characters_is_an_empty_cue() -> None:
    result = parse("Alex: one\n\nPriya: \u200b\u200e".encode(), "a.txt")

    assert _rows(result) == [("Alex", None, None, "one")]
    assert _warnings(result) == [(3, "empty_cue")]


def test_canonical_negative_ms_is_bad_timestamp() -> None:
    result = parse(b'{"passages": [{"text": "a", "start_ms": -5, "end_ms": 10}]}', "a.json")

    assert _rows(result) == [(None, None, 10, "a")]
    assert [(w.code, w.path) for w in result.warnings if w.code != "no_speaker"] == [
        ("bad_timestamp", "$.passages[0].start_ms")
    ]


@pytest.mark.parametrize(
    "content",
    [
        b"[" * 200_000 + b"]" * 200_000,
        b'{"a":' * 100_000 + b"1" + b"}" * 100_000,
        b'{"segments": [{"start": ' + b"9" * 10_000 + b', "end": 1, "text": "a"}]}',
    ],
    ids=["deep-array", "deep-object", "long-number"],
)
def test_json_bombs_are_invalid_json(content: bytes) -> None:
    result = parse(content, "a.json")

    # The decoder refuses what it cannot nest; what it can is simply the wrong shape.
    assert len(result.errors) == 1
    assert result.errors[0].code in ("invalid_json", "invalid_structure")
    assert result.passages == ()


def test_whisper_segment_with_empty_text_is_skipped() -> None:
    result = parse(b'{"segments": [{"start": 0, "end": 1, "text": "  "}, {"start": 1, "end": 2, "text": "b"}]}')

    assert _rows(result) == [(None, 1000, 2000, "b")]
    assert [(w.code, w.path) for w in result.warnings][0] == ("empty_cue", "$.segments[0]")
