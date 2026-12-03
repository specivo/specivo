"""Transcript parsers: the happy path of every source shape, detection and the name rule.

Pure logic, no database. Fixtures are hand-written samples in
``tests/fixtures/transcripts/``; every passage field is asserted.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from specivo.conversations.transcripts import ParseResult, SpeakerCount, parse

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"


def _fixture(name: str, format: str | None = None) -> ParseResult:
    return parse((FIXTURES / name).read_bytes(), name, format)


def _rows(result: ParseResult) -> list[tuple[object, ...]]:
    return [(p.position, p.speaker, p.start_ms, p.end_ms, p.text, p.line) for p in result.passages]


def _codes(result: ParseResult) -> list[tuple[int | None, str]]:
    return [(w.line, w.code) for w in result.warnings]


def test_teams_vtt_voice_spans_styling_and_thai() -> None:
    result = _fixture("teams.vtt")

    assert result.ok
    assert result.format == "vtt"
    assert _rows(result) == [
        (1, "Alex Kim", 5000, 8500, "We ship on Friday.", 11),
        (2, "Priya Nair", 9000, 12250, "Agreed, the build is green.", 15),
        (3, "Somchai Jaidee", 12500, 15000, "สวัสดีครับ ทุกคน", 19),
    ]
    assert result.speakers == (
        SpeakerCount("Alex Kim", 1),
        SpeakerCount("Priya Nair", 1),
        SpeakerCount("Somchai Jaidee", 1),
    )
    # <i></i> inside the second cue; voice tags are not counted as stripped markup.
    assert _codes(result) == [(15, "markup_stripped")]


def test_zoom_vtt_name_prefixes_colons_in_text_and_urls() -> None:
    result = _fixture("zoom.vtt")

    assert _rows(result) == [
        (1, "Priya Nair", 1000, 3000, "Agreed.", 5),
        (2, "Alex Kim", 3500, 6000, "The review starts at 3:15 pm, see https://example.com/plan.", 9),
        # In a file of "Name: text" cues, "Note:" is a speaker too (documented rule).
        (3, "Note", 6000, 7000, "this is fine", 13),
    ]
    assert result.warnings == ()


def test_generic_vtt_without_hours_class_spans_timestamp_tags_and_entities() -> None:
    result = _fixture("generic.vtt")

    assert _rows(result) == [
        (1, None, 1000, 3000, "Welcome back to the & weekly sync.", 6),
        (2, None, 3000, 5500, "Next we review the roadmap.", 9),
    ]
    assert result.speakers == ()
    assert _codes(result) == [(6, "markup_stripped"), (6, "no_speaker")]
    assert result.warnings[0].message == "5 formatting tags were removed from cue text."
    assert result.warnings[1].message == "2 of 2 passages have no speaker."


def test_srt_with_bom_crlf_brackets_font_and_overrides() -> None:
    raw = (FIXTURES / "crlf_bom.srt").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw

    result = _fixture("crlf_bom.srt")

    assert result.format == "srt"
    assert _rows(result) == [
        (1, "Alex Kim", 1000, 2500, "Morning, everyone.", 3),
        (2, "Priya Nair", 2600, 4000, "Two items today: budget and hiring.", 7),
        (3, "Alex Kim", 4000, 5000, "Let us start.", 12),
    ]
    assert result.speakers == (SpeakerCount("Alex Kim", 2), SpeakerCount("Priya Nair", 1))
    assert _codes(result) == [(3, "markup_stripped")]


def test_whisperx_json_speakers_seconds_to_ms_words_ignored() -> None:
    result = _fixture("whisperx.json")

    assert result.format == "whisperx_json"
    assert _rows(result) == [
        (1, "SPEAKER_00", 31, 2500, "We ship on Friday.", None),
        (2, "SPEAKER_01", 2750, 4000, "Agreed, the build is green.", None),
    ]
    assert result.warnings == ()


def test_plain_whisper_json_gives_one_no_speaker_summary() -> None:
    result = _fixture("whisper.json")

    assert _rows(result) == [
        (1, None, 0, 1500, "Welcome back.", None),
        (2, None, 1500, 3250, "Next item.", None),
    ]
    assert [(w.code, w.message) for w in result.warnings] == [("no_speaker", "2 of 2 passages have no speaker.")]
    assert result.warning_counts == {"no_speaker": 1}


def test_plain_text_multi_line_turns_and_three_time_notations() -> None:
    result = _fixture("plain.txt")

    assert result.format == "plain"
    assert _rows(result) == [
        (1, "Alex Kim", 5000, None, "We ship on Friday. The build is green and the notes are in the wiki.", 1),
        (2, "Priya Nair", 20000, None, "Agreed.", 5),
        (3, "Dr. Lee", 62000, None, "One question: who owns the release notes?", 6),
        (4, "Mary-Jane O'Neil", None, None, "I do.", 7),
    ]
    assert result.warnings == ()


def test_google_meet_timestamp_lines() -> None:
    result = _fixture("meet.txt")

    assert _rows(result) == [
        (1, None, None, None, "Weekly sync - Transcript", 1),
        (2, "Alex Kim", 0, None, "Good morning.", 4),
        (3, "Priya Nair", None, None, "Morning, two items today.", 5),
        (4, "Alex Kim", 300000, None, "Let us wrap up.", 9),
    ]
    assert _codes(result) == [(1, "no_speaker")]


def test_zoom_saved_captions_take_the_next_line_whatever_it_holds() -> None:
    result = _fixture("zoom_captions.txt")

    assert _rows(result) == [
        (1, "Alex Kim", 5000, None, "We ship on Friday.", 2),
        (2, "Priya Nair", 9000, None, "Note: the build is green.", 4),
        (3, "Somchai Jaidee", 12000, None, "สวัสดีครับ ทุกคน", 6),
    ]


def test_canonical_json_thai_and_script_as_data() -> None:
    result = _fixture("canonical.json")

    assert result.format == "specivo_json"
    assert _rows(result) == [
        (1, "Alex Kim", 5000, 8500, "We ship on Friday.", None),
        (2, "สมชาย ใจดี", 9000, None, "สวัสดีครับ ทุกคน", None),
        (3, None, None, None, "<script>alert(1)</script> is data", None),
    ]


def test_acceptance_teams_cue() -> None:
    content = b"WEBVTT\n\n00:00:05.000 --> 00:00:08.500\n<v Alex Kim>We ship on Friday.</v>\n"

    result = parse(content, "meeting.vtt")

    assert _rows(result) == [(1, "Alex Kim", 5000, 8500, "We ship on Friday.", 4)]
    assert result.warnings == () and result.errors == ()


def test_script_tag_in_a_cue_is_literal_text() -> None:
    content = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nRun <script>alert(1)</script> &lt;b&gt;now\n"

    result = parse(content, "x.vtt")

    assert result.passages[0].text == "Run <script>alert(1)</script> <b>now"
    assert result.warnings[0].code == "no_speaker"


# --- Name rule -------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "speaker", "text"),
    [
        ("Alex Kim: Hello", "Alex Kim", "Hello"),
        ("Jean-Luc Martin: Hello", "Jean-Luc Martin", "Hello"),
        ("J. R. Smith: Hello", "J. R. Smith", "Hello"),
        ("Dr. Lee: Hello", "Dr. Lee", "Hello"),
        ("Alex (Guest): Hello", "Alex (Guest)", "Hello"),
        ("SPEAKER_01: Hello", "SPEAKER_01", "Hello"),
        ("สมชาย ใจดี: สวัสดีครับ", "สมชาย ใจดี", "สวัสดีครับ"),
        ("Alex: Note: 3:15 pm", "Alex", "Note: 3:15 pm"),
        # Not names: text.
        ("Well. I think: yes", None, "Well. I think: yes"),
        ("See https://example.com today", None, "See https://example.com today"),
        ("Meeting at 3:15 is moved", None, "Meeting at 3:15 is moved"),
        ("We agreed on the plan for next week: ship", None, "We agreed on the plan for next week: ship"),
        ("Wow! Really: yes", None, "Wow! Really: yes"),
        ("1st point: budget", None, "1st point: budget"),
        (f"{'A' * 81}: long", None, f"{'A' * 81}: long"),
    ],
)
def test_plain_name_rule(line: str, speaker: str | None, text: str) -> None:
    result = parse(line.encode(), "notes.txt")

    assert [(p.speaker, p.text) for p in result.passages] == [(speaker, text)]


def test_name_of_eighty_characters_is_a_name() -> None:
    name = "A" * 80

    result = parse(f"{name}: hi".encode(), "notes.txt")

    assert result.passages[0].speaker == name


def test_lone_prefix_in_unlabelled_vtt_stays_text() -> None:
    content = (
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello everyone.\n\n"
        b"00:00:03.000 --> 00:00:04.000\nNote: this is fine\n\n"
        b"00:00:05.000 --> 00:00:06.000\nThanks.\n"
    )

    result = parse(content, "x.vtt")

    assert [(p.speaker, p.text) for p in result.passages] == [
        (None, "Hello everyone."),
        (None, "Note: this is fine"),
        (None, "Thanks."),
    ]


def test_single_cue_with_prefix_is_a_speaker() -> None:
    result = parse(b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nPriya Nair: Agreed.\n", "x.vtt")

    assert [(p.speaker, p.text) for p in result.passages] == [("Priya Nair", "Agreed.")]


def test_voice_tag_wins_over_prefix() -> None:
    content = b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Alex Kim>Note: ship it</v>\n"

    result = parse(content, "x.vtt")

    assert [(p.speaker, p.text) for p in result.passages] == [("Alex Kim", "Note: ship it")]


# --- Detection --------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("teams.vtt", "vtt"),
        ("zoom.vtt", "vtt"),
        ("generic.vtt", "vtt"),
        ("crlf_bom.srt", "srt"),
        ("whisperx.json", "whisperx_json"),
        ("whisper.json", "whisperx_json"),
        ("plain.txt", "plain"),
        ("meet.txt", "plain"),
        ("zoom_captions.txt", "plain"),
        ("canonical.json", "specivo_json"),
    ],
)
def test_detection_from_content_without_a_filename(name: str, expected: str) -> None:
    result = parse((FIXTURES / name).read_bytes())

    assert result.ok
    assert result.format == expected


@pytest.mark.parametrize(
    ("content", "filename", "expected"),
    [
        (b"WEBVTT\n\n00:01.000 --> 00:02.000\nhi\n", "upload.txt", "vtt"),
        (b"1\n00:00:01,000 --> 00:00:02,000\nhi\n", None, "srt"),
        (b"00:00:01,000 --> 00:00:02,000\nhi\n", "a.srt", "srt"),
        (b'{"passages": [{"text": "hi"}]}', "a.txt", "specivo_json"),
        (b"Alex: hi\n", "notes.TXT", "plain"),
        (b"Alex: hi\n", "notes", "plain"),
        (b"00:00:01.000 --> 00:00:02.000\nhi\n", "C:\\exports\\call.VTT", "vtt"),
    ],
)
def test_detection_rules(content: bytes, filename: str | None, expected: str) -> None:
    assert parse(content, filename).format == expected


def test_unknown_extension_without_a_signature_is_unknown_format() -> None:
    result = parse(b"Alex: hi\n", "minutes.docx")

    assert [(e.code, e.line) for e in result.errors] == [("unknown_format", None)]
    assert result.passages == ()


def test_explicit_format_overrides_detection() -> None:
    content = (FIXTURES / "zoom.vtt").read_bytes()

    result = parse(content, "zoom.vtt", "plain")

    assert result.format == "plain"
    assert result.passages[0].text.startswith("WEBVTT")


def test_explicit_unknown_format_is_refused() -> None:
    result = parse(b"Alex: hi", "a.txt", "docx")

    assert result.format is None
    assert [e.code for e in result.errors] == ["unknown_format"]


def test_to_dict_is_json_ready() -> None:
    data = _fixture("teams.vtt").to_dict()

    assert data["format"] == "vtt"
    assert data["passages"][0] == {
        "position": 1,
        "speaker": "Alex Kim",
        "start_ms": 5000,
        "end_ms": 8500,
        "text": "We ship on Friday.",
        "line": 11,
    }
    assert data["speakers"][0] == {"label": "Alex Kim", "count": 1}
    assert data["warnings"] == [
        {
            "line": 15,
            "code": "markup_stripped",
            "message": "2 formatting tags were removed from cue text.",
            "path": None,
        }
    ]
    assert data["errors"] == []
