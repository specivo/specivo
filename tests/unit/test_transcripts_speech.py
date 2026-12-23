"""The Specivo Speech transcript parser (``speech-transcript`` version 1).

Pure logic, no database. ``speech_transcript.json`` is written from the
published JSON Schema of Specivo Speech, of which
``speech-transcript-1.schema.json`` is a copy (``schemas/`` of the
specivo-speech repository); the first test keeps the fixture valid against it.
Variants are built from the fixture in each test.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from specivo.conversations.schemas.transcript import TranscriptPreviewOut
from specivo.conversations.transcripts import (
    INFO_CODES,
    IssueCode,
    ParseResult,
    SpeakerCount,
    parse,
    parse_speech_transcript,
)
from specivo.conversations.transcripts.speech import MAX_UNLISTED_SPEAKERS

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"
SAMPLE = json.loads((FIXTURES / "speech_transcript.json").read_text(encoding="utf-8"))


def _doc(**changes: Any) -> dict[str, Any]:
    document = copy.deepcopy(SAMPLE)
    document.update(changes)
    return document


def _parse(document: Any, filename: str | None = "transcript.json", format: str | None = None) -> ParseResult:
    return parse(json.dumps(document, ensure_ascii=False).encode(), filename, format)


def _rows(result: ParseResult) -> list[tuple[object, ...]]:
    return [(p.position, p.speaker, p.start_ms, p.end_ms, p.text) for p in result.passages]


def _issues(issues: tuple[Any, ...]) -> list[tuple[str, str | None]]:
    return [(i.code, i.path) for i in issues]


def test_the_fixture_is_valid_against_the_published_schema() -> None:
    schema = json.loads((FIXTURES / "speech-transcript-1.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(SAMPLE)


def test_two_speakers_get_their_labels_and_exact_times() -> None:
    result = parse((FIXTURES / "speech_transcript.json").read_bytes(), "speech_transcript.json")

    assert result.ok, result.errors
    assert result.format == "speech-transcript"
    assert _rows(result) == [
        (1, "Speaker 1", 1200, 5840, "Good morning, let us start with the release plan."),
        (2, "Speaker 2", 6310, 9900, "Sure, the build is green."),
        (3, "Speaker 1", 10400, 14400, "สวัสดีครับ เริ่มประชุมกันเลยนะครับ"),
        (4, "Speaker 2", 15000, 16920, "Agreed."),
    ]
    assert all(p.line is None for p in result.passages)
    assert result.speakers == (SpeakerCount("Speaker 1", 2), SpeakerCount("Speaker 2", 2))


def test_service_warnings_and_models_are_in_the_report() -> None:
    result = _parse(SAMPLE)

    assert [(w.code, w.message, w.path) for w in result.warnings] == [
        (
            "speech_warning",
            "word_timings_unavailable (alignment, th, segments: 1): "
            "No alignment model is installed for th; these segments have no word timings.",
            "$.warnings[0]",
        ),
        ("speech_model", "vad: silero-vad-v5 (local, cpu)", "$.stages[1]"),
        (
            "speech_model",
            "recognition: th whisper-th-large-v3-combined, en whisper-large-v3 (local, cuda)",
            "$.stages[2]",
        ),
        ("speech_model", "alignment, partial (no_model): en wav2vec2-base-960h-en", "$.stages[3]"),
        ("speech_model", "diarization: pyannote-community-1 (local, cuda)", "$.stages[4]"),
    ]
    assert result.warning_counts == {"speech_warning": 1, "speech_model": 4}


def test_models_inform_and_are_not_counted_as_warnings() -> None:
    result = _parse(SAMPLE)
    report = TranscriptPreviewOut.model_validate(
        {**result.to_dict(), "passage_count": len(result.passages), "passages": []}
    )

    assert report.warning_total == 1


def test_a_remote_stage_says_where_the_audio_went() -> None:
    stage = {
        "stage": "recognition",
        "status": "ok",
        "model": "cloud-asr-2",
        "location": "remote",
        "vendor": "Example Cloud",
        "region": "ap-southeast-1",
        "fallback_from": "whisper-large-v3",
    }
    result = _parse(_doc(stages=[stage]))

    assert [w.message for w in result.warnings if w.code == "speech_model"] == [
        "recognition: cloud-asr-2 (remote, Example Cloud, ap-southeast-1, after whisper-large-v3 failed)"
    ]


def test_a_partial_transcript_is_a_warning() -> None:
    result = _parse(_doc(complete=False, warnings=[], stages=[]))

    assert result.ok
    assert _issues(result.warnings) == [("speech_warning", "$.complete")]


def test_version_two_is_refused_with_a_structured_error() -> None:
    result = _parse(_doc(version=2))

    assert not result.ok
    assert result.format == "speech-transcript"
    assert result.passages == ()
    assert _issues(result.errors) == [("unsupported_version", "$.version")]
    assert "version 2" in result.errors[0].message
    # Nothing else of an unknown version is read: its warnings and models are not reported.
    assert result.warnings == ()


@pytest.mark.parametrize("version", ["1", 1.0, True, None])
def test_a_version_that_is_not_an_integer_is_invalid_structure(version: object) -> None:
    result = _parse(_doc(version=version))

    assert _issues(result.errors) == [("invalid_structure", "$.version")]


def test_a_malformed_segment_is_reported_with_its_index() -> None:
    document = _doc()
    document["segments"][1]["start_ms"] = "6.31"
    del document["segments"][2]["end_ms"]
    document["segments"][3] = "Agreed."

    result = _parse(document)

    assert not result.ok
    assert result.passages == ()
    assert _issues(result.errors) == [
        ("invalid_structure", "$.segments[1].start_ms"),
        ("invalid_structure", "$.segments[2].end_ms"),
        ("invalid_structure", "$.segments[3]"),
    ]


@pytest.mark.parametrize(
    ("change", "path"),
    [
        ({"segments": None}, "$.segments"),
        ({"speakers": [{"id": "S1"}]}, "$.speakers[0].label"),
        ({"speakers": ["S1"]}, "$.speakers[0]"),
        ({"speakers": "S1"}, "$.speakers"),
    ],
)
def test_broken_top_level_lists_are_invalid_structure(change: dict[str, Any], path: str) -> None:
    result = _parse(_doc(**change))

    assert not result.ok
    assert path in [e.path for e in result.errors]


def test_an_unlisted_speaker_id_is_imported_as_a_label_to_map() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][0]["speaker"] = "S9"
    document["segments"][2]["speaker"] = "S9"

    result = _parse(document)

    assert result.ok, result.errors
    assert [p.speaker for p in result.passages] == ["Speaker S9", "Speaker 2", "Speaker S9", "Speaker 2"]
    assert result.speakers == (SpeakerCount("Speaker S9", 2), SpeakerCount("Speaker 2", 2))
    assert [(w.code, w.message, w.path) for w in result.warnings] == [
        (
            "unlisted_speaker",
            'The speaker id "S9" is not in "speakers": '
            '2 segments show as "Speaker S9"; map that label after the import.',
            "$.segments[0].speaker",
        )
    ]


def test_each_unlisted_id_is_one_warning_and_a_missing_list_is_no_error() -> None:
    document = _doc(speakers=None, warnings=[], stages=[])

    result = _parse(document)

    assert result.ok, result.errors
    assert [p.speaker for p in result.passages] == ["Speaker S1", "Speaker S2", "Speaker S1", "Speaker S2"]
    assert [(w.code, w.path) for w in result.warnings] == [
        ("unlisted_speaker", "$.segments[0].speaker"),
        ("unlisted_speaker", "$.segments[1].speaker"),
    ]
    assert result.warning_counts == {"unlisted_speaker": 2}


def test_a_stand_in_label_never_takes_a_listed_label() -> None:
    document = _doc(warnings=[], stages=[])
    document["speakers"][1]["label"] = "Speaker S9"
    document["segments"][0]["speaker"] = "S9"

    result = _parse(document)

    assert [p.speaker for p in result.passages][:2] == ["Speaker S9 (2)", "Speaker S9"]
    assert '1 segment shows as "Speaker S9 (2)"' in result.warnings[0].message


def test_an_unlisted_blank_id_has_no_speaker() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][0]["speaker"] = " \u200b "

    result = _parse(document)

    assert result.ok
    assert result.passages[0].speaker is None
    assert result.warnings[0].message == 'A blank speaker id is not in "speakers": 1 segment has no speaker.'
    assert result.warnings[0].code == "unlisted_speaker"


def test_an_unlisted_id_does_not_hide_a_malformed_segment() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][0]["speaker"] = "S9"
    del document["segments"][1]["text"]

    result = _parse(document)

    assert _issues(result.errors) == [("invalid_structure", "$.segments[1].text")]
    assert result.passages == ()


def test_a_repeated_speaker_id_is_invalid_structure() -> None:
    document = _doc()
    document["speakers"].append({"id": "S1", "label": "Speaker 3", "speech_ms": 0, "segment_count": 0})

    result = _parse(document)

    assert _issues(result.errors) == [("invalid_structure", "$.speakers[2]")]


def test_without_diarization_passages_have_no_speaker() -> None:
    document = _doc(speakers=[], warnings=[], stages=[])
    for segment in document["segments"]:
        segment["speaker"] = None

    result = _parse(document)

    assert result.ok
    assert [p.speaker for p in result.passages] == [None] * 4
    assert _issues(result.warnings) == [("no_speaker", None)]


def test_unknown_fields_and_values_are_ignored() -> None:
    document = _doc(future_field={"a": 1}, stats=None, languages="later")
    document["segments"][0]["emotion"] = "calm"
    document["segments"][0]["flags"] = ["edited", "something_new"]
    document["speakers"][0]["voiceprint"] = [0.1, 0.2]
    document["stages"] = [
        {"stage": "summarise", "status": "ok", "model": "summary-1", "extra": True},
        "not an object",
        {"stage": "recognition", "status": "ok"},
        {"stage": "alignment", "status": "ok", "models": {"en": 7}},
    ]
    document["warnings"] = [
        {"code": "brand_new_code", "message": "Something new.", "ranges": [{"start_ms": 1, "end_ms": 2}]},
        {"message": "No code: skipped."},
        42,
    ]

    result = _parse(document)

    assert result.ok, result.errors
    assert len(result.passages) == 4
    assert [(w.code, w.message) for w in result.warnings] == [
        ("speech_warning", "brand_new_code: Something new."),
        ("speech_model", "summarise: summary-1"),
    ]


def test_service_text_is_cleaned_and_bounded() -> None:
    warnings = [{"code": "w​\x07x", "message": "line\none   " + "x" * 1000}] * 80
    result = _parse(_doc(warnings=warnings, stages=[]))

    speech = [w for w in result.warnings if w.code == "speech_warning"]
    assert len(speech) == 20
    assert speech[0].message.startswith("wx: line one xxx")
    assert len(speech[0].message) <= 4 + 300
    assert speech[0].message.endswith("…")


def test_segment_text_is_cleaned_like_the_other_parsers() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][0]["text"] = "  Good​ morning,\n\tteam.  "
    document["segments"][3]["text"] = " ​ "

    result = _parse(document)

    assert result.passages[0].text == "Good morning, team."
    assert len(result.passages) == 3
    assert _issues(result.warnings) == [("empty_cue", "$.segments[3]")]


def test_end_before_start_keeps_the_passage_without_times() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][3]["end_ms"] = 100

    result = _parse(document)

    assert result.ok
    assert (result.passages[3].start_ms, result.passages[3].end_ms) == (None, None)
    assert _issues(result.warnings) == [("bad_timestamp", "$.segments[3]")]


def test_the_passage_limits_apply() -> None:
    segment = {"start_ms": 0, "end_ms": 1, "speaker": None, "text": "x"}
    result = _parse(_doc(speakers=[], segments=[segment] * 40_001))

    assert _issues(result.errors) == [("too_many_passages", None)]


# Detection: by "format" only, and WhisperX keeps winning for WhisperX files.


@pytest.mark.parametrize("filename", [None, "transcript.json", "transcript.txt"])
def test_a_speech_transcript_is_detected_by_its_format_key(filename: str | None) -> None:
    assert _parse(SAMPLE, filename).format == "speech-transcript"


def test_whisperx_files_are_still_whisperx() -> None:
    for name in ("whisperx.json", "whisper.json"):
        result = parse((FIXTURES / name).read_bytes(), name)
        assert result.ok
        assert result.format == "whisperx_json"


@pytest.mark.parametrize(
    "document",
    [
        # The old private service's shape and a look-alike without the format key.
        {"v": 2, "meta": {}, "segments": [{"id": 0, "start": 1.0, "end": 2.0, "text": "Hello.", "speaker": None}]},
        {"version": 1, "segments": [{"start": 1.0, "end": 2.0, "text": "Hello."}]},
        {"format": "speech_transcript", "segments": [{"start": 1.0, "end": 2.0, "text": "Hello."}]},
    ],
)
def test_json_without_the_format_key_is_not_a_speech_transcript(document: dict[str, Any]) -> None:
    assert _parse(document).format == "whisperx_json"


def test_a_canonical_specivo_file_stays_specivo_json() -> None:
    result = parse((FIXTURES / "canonical.json").read_bytes(), "canonical.json")

    assert result.format == "specivo_json"


def test_speech_transcript_chosen_for_a_whisperx_file_is_refused() -> None:
    result = parse((FIXTURES / "whisperx.json").read_bytes(), "whisperx.json", "speech-transcript")

    assert not result.ok
    assert ("invalid_structure", "$.format") in _issues(result.errors)


def test_speech_transcript_chosen_as_whisperx_is_read_as_whisperx() -> None:
    result = _parse(SAMPLE, format="whisperx_json")

    # The person's choice wins: WhisperX reads seconds in "start" and "end", which this file lacks.
    assert result.format == "whisperx_json"
    assert [(p.speaker, p.start_ms) for p in result.passages][:2] == [("S1", None), ("S2", None)]
    assert "bad_timestamp" in result.warning_counts


def test_parse_speech_transcript_takes_the_loaded_document() -> None:
    from_file = _parse(SAMPLE)
    from_job = parse_speech_transcript(copy.deepcopy(SAMPLE))

    assert from_job == from_file
    refused = parse_speech_transcript(_doc(version=3))
    assert refused.format == "speech-transcript"
    assert _issues(refused.errors) == [("unsupported_version", "$.version")]
    assert _issues(parse_speech_transcript(["not", "an", "object"]).errors) == [("invalid_structure", "$")]


def test_the_info_codes_are_the_model_entries() -> None:
    assert frozenset({IssueCode.SPEECH_MODEL.value}) == INFO_CODES


@pytest.mark.parametrize("version", [-(10**4000), 10**4000, -1, 0])
def test_an_odd_version_number_gives_a_short_message(version: int) -> None:
    result = _parse(_doc(version=version))

    assert _issues(result.errors) == [("unsupported_version", "$.version")]
    assert len(result.errors[0].message) < 200


def test_a_wrong_format_and_version_are_both_reported() -> None:
    result = _parse(_doc(format="other", version=2), format="speech-transcript")

    assert _issues(result.errors) == [("invalid_structure", "$.format"), ("unsupported_version", "$.version")]


def test_a_label_of_invisible_characters_falls_back_to_the_id() -> None:
    document = _doc(warnings=[], stages=[])
    document["speakers"][0]["label"] = " \u200b "

    result = _parse(document)

    assert [p.speaker for p in result.passages] == ["S1", "Speaker 2", "S1", "Speaker 2"]


def test_two_speakers_with_one_label_stay_apart() -> None:
    document = _doc(warnings=[], stages=[])
    document["speakers"][1]["label"] = "Speaker 1"

    result = _parse(document)

    assert result.ok
    assert result.speakers == (SpeakerCount("Speaker 1", 2), SpeakerCount("Speaker 1 (2)", 2))
    assert _issues(result.warnings) == [("speech_warning", "$.speakers[1]")]


@pytest.mark.parametrize("key", ["start_ms", "end_ms"])
def test_a_null_time_is_invalid_structure(key: str) -> None:
    document = _doc()
    document["segments"][2][key] = None

    result = _parse(document)

    assert _issues(result.errors) == [("invalid_structure", f"$.segments[2].{key}")]
    assert "missing or null" in result.errors[0].message


def test_service_entries_leave_room_for_the_parser_warnings() -> None:
    segments = [{"start_ms": 0, "end_ms": 10**12, "speaker": None, "text": f"Line {i}."} for i in range(300)]
    stages = [{"stage": "recognition", "status": "ok", "model": f"model-{i}"} for i in range(80)]
    warnings = [{"code": "language_uncertain", "message": "Unsure."}] * 80
    result = _parse(_doc(speakers=[], segments=segments, stages=stages, warnings=warnings, complete=False))

    listed = [w.code for w in result.warnings]
    assert listed.count("speech_warning") + listed.count("speech_model") == 41
    assert listed.count("bad_timestamp") == 200 - 41
    assert result.warning_counts["bad_timestamp"] == 300


def test_many_unlisted_ids_sharing_a_base_get_distinct_labels() -> None:
    # Each id cleans to "S1" (the invisible characters go), so every one needs a number.
    ids = ["S1"] + ["S1" + "\u200b" * i for i in range(1, MAX_UNLISTED_SPEAKERS)]
    segments = [{"start_ms": i, "end_ms": i + 1, "speaker": sid, "text": "Hello."} for i, sid in enumerate(ids)]

    result = _parse(_doc(speakers=[{"id": "X", "label": "Speaker S1 (3)"}], segments=segments, warnings=[], stages=[]))

    assert result.ok, result.errors
    labels = [p.speaker for p in result.passages]
    assert len(set(labels)) == MAX_UNLISTED_SPEAKERS
    assert labels[:4] == ["Speaker S1", "Speaker S1 (2)", "Speaker S1 (4)", "Speaker S1 (5)"]
    assert "Speaker S1 (3)" not in labels


def test_too_many_unlisted_ids_is_invalid_structure() -> None:
    segments = [
        {"start_ms": i, "end_ms": i + 1, "speaker": f"X{i}", "text": "Hello."} for i in range(MAX_UNLISTED_SPEAKERS + 1)
    ]

    result = _parse(_doc(speakers=[], segments=segments, warnings=[], stages=[]))

    assert _issues(result.errors) == [("invalid_structure", f"$.segments[{MAX_UNLISTED_SPEAKERS}].speaker")]
    assert result.passages == ()


def test_listed_labels_that_collide_after_numbering_stay_apart() -> None:
    speakers = [{"id": "a", "label": "A (2)"}, {"id": "b", "label": "A"}, {"id": "x", "label": "A"}]
    segments = [{"start_ms": i, "end_ms": i + 1, "speaker": sid, "text": "Hello."} for i, sid in enumerate("abx")]

    result = _parse(_doc(speakers=speakers, segments=segments, warnings=[], stages=[]))

    assert [p.speaker for p in result.passages] == ["A (2)", "A", "A (3)"]


def test_a_stand_in_never_takes_a_numbered_listed_label() -> None:
    document = _doc(warnings=[], stages=[])
    document["speakers"][1]["label"] = "Speaker 1"
    document["segments"][0]["speaker"] = "1"

    result = _parse(document)

    # Listed: "Speaker 1" and "Speaker 1 (2)"; the unlisted id "1" takes the next free one.
    assert [p.speaker for p in result.passages] == ["Speaker 1 (3)", "Speaker 1 (2)", "Speaker 1", "Speaker 1 (2)"]


def test_a_long_unlisted_id_is_cut_in_the_label_and_the_message() -> None:
    document = _doc(warnings=[], stages=[])
    document["segments"][0]["speaker"] = "L" * 300

    result = _parse(document)

    label = result.passages[0].speaker
    assert label is not None and len(label) == len("Speaker ") + 80
    assert label.endswith("…")
    assert "speaker_truncated" not in result.warning_counts
    assert '"' + "L" * 39 + '…"' in result.warnings[0].message


def test_unlisted_ids_list_twenty_and_count_all() -> None:
    segments = [{"start_ms": i, "end_ms": i + 1, "speaker": f"X{i}", "text": f"Line {i}."} for i in range(30)]

    result = _parse(_doc(speakers=[], segments=segments, warnings=[], stages=[]))

    assert result.ok
    assert [w.code for w in result.warnings].count("unlisted_speaker") == 20
    assert result.warning_counts["unlisted_speaker"] == 30


def test_the_unlisted_cap_keeps_the_errors_found_before() -> None:
    segments = [
        {"start_ms": i, "end_ms": i + 1, "speaker": f"X{i}", "text": "Hello."} for i in range(MAX_UNLISTED_SPEAKERS + 1)
    ]
    segments[0]["start_ms"] = "0"

    result = _parse(_doc(speakers=[], segments=segments, warnings=[], stages=[]))

    assert _issues(result.errors) == [
        ("invalid_structure", "$.segments[0].start_ms"),
        ("invalid_structure", f"$.segments[{MAX_UNLISTED_SPEAKERS}].speaker"),
    ]
