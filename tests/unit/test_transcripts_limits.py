"""Transcript parsers: limits, random input, determinism and the canonical round trip.

Pure logic, no database. The random tests use seeded generators (no Hypothesis
in the dev dependencies), so a failure reproduces from its parameter id.
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path

import pytest

from specivo.conversations.transcripts import FATAL_CODES, FORMATS, ParseResult, parse, to_canonical_json
from specivo.conversations.transcripts.text import SRT_TAGS, VTT_TAGS, split_long
from specivo.core.constants import (
    TRANSCRIPT_MAX_BYTES,
    TRANSCRIPT_MAX_PASSAGE_CHARS,
    TRANSCRIPT_MAX_PASSAGES,
    TRANSCRIPT_MAX_REPORTED_ISSUES,
)

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "transcripts"

_INVISIBLE = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ufeff\u200b\ud800-\udfff]")
_CUE_TAGS = {"vtt": VTT_TAGS, "srt": SRT_TAGS}


def _cues(count: int) -> bytes:
    lines = ["WEBVTT", ""]
    for i in range(count):
        seconds, millis = divmod(i, 1000)
        stamp = f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}.{millis:03}"
        lines += [f"{stamp} --> {stamp}", f"c{i}", ""]
    return "\n".join(lines).encode()


# --- Size --------------------------------------------------------------------


def _padded(size: int) -> bytes:
    head = b"Alex: hello\n"
    return head + b"x" * (size - len(head))


def test_file_of_exactly_the_size_limit_is_read() -> None:
    result = parse(_padded(TRANSCRIPT_MAX_BYTES), "a.txt")

    assert result.ok
    assert sum(len(p.text) for p in result.passages) == TRANSCRIPT_MAX_BYTES - len("Alex: \n")
    assert all(len(p.text) <= TRANSCRIPT_MAX_PASSAGE_CHARS for p in result.passages)
    assert result.warning_counts == {"long_passage_split": 1}


def test_one_byte_over_the_size_limit_is_too_large() -> None:
    result = parse(_padded(TRANSCRIPT_MAX_BYTES + 1), "a.txt")

    assert [(e.code, e.line) for e in result.errors] == [("too_large", None)]
    assert result.passages == ()


# --- Passage count -------------------------------------------------------------


def test_exactly_the_passage_limit_is_read() -> None:
    result = parse(_cues(TRANSCRIPT_MAX_PASSAGES), "a.vtt")

    assert result.ok
    assert len(result.passages) == TRANSCRIPT_MAX_PASSAGES
    assert result.passages[-1].position == TRANSCRIPT_MAX_PASSAGES


def test_one_passage_over_the_limit_fails() -> None:
    result = parse(_cues(TRANSCRIPT_MAX_PASSAGES + 1), "a.vtt")

    assert [e.code for e in result.errors] == ["too_many_passages"]
    assert result.errors[0].line == 3 + 3 * TRANSCRIPT_MAX_PASSAGES + 1
    assert result.passages == ()


def test_millions_of_tiny_cues_stop_early() -> None:
    content = b"a\n\n" * (TRANSCRIPT_MAX_BYTES // 3)

    started = time.monotonic()
    result = parse(content, "a.srt")

    assert [e.code for e in result.errors] == ["too_many_passages"]
    assert time.monotonic() - started < 10


def test_json_segment_count_over_the_raw_limit_fails_before_parsing_segments() -> None:
    content = json.dumps({"segments": [1] * (2 * TRANSCRIPT_MAX_PASSAGES + 1)}).encode()

    result = parse(content, "a.json")

    assert [e.code for e in result.errors] == ["too_many_passages"]


def test_reported_warnings_are_capped_but_counted() -> None:
    cues = [f"00:00:0X.000 --> 00:00:01.000\nc{i}" for i in range(TRANSCRIPT_MAX_REPORTED_ISSUES + 50)]

    result = parse(("WEBVTT\n\n" + "\n\n".join(cues)).encode(), "a.vtt")

    assert len(result.warnings) == TRANSCRIPT_MAX_REPORTED_ISSUES
    assert result.warning_counts["bad_timestamp"] == TRANSCRIPT_MAX_REPORTED_ISSUES + 50
    assert result.warning_counts["no_speaker"] == 1


# --- Passage length --------------------------------------------------------------


def test_passage_of_exactly_the_limit_is_not_split() -> None:
    text = "a" * TRANSCRIPT_MAX_PASSAGE_CHARS

    result = parse(f"Alex: {text}".encode(), "a.txt")

    assert [p.text for p in result.passages] == [text]
    assert result.warning_counts == {}


def test_passage_one_over_the_limit_is_split_at_the_sentence_end() -> None:
    first = "a" * 6000 + "."
    second = "b" * (TRANSCRIPT_MAX_PASSAGE_CHARS - len(first))
    content = f"00:00:00.000 --> 00:00:10.001\n{first} {second}"

    result = parse(("WEBVTT\n\n" + content).encode(), "a.vtt")

    assert len(first) + 1 + len(second) == TRANSCRIPT_MAX_PASSAGE_CHARS + 1
    assert [p.text for p in result.passages] == [first, second]
    # The time span is shared in proportion to the length of the pieces.
    assert [(p.start_ms, p.end_ms) for p in result.passages] == [(0, 6001), (6001, 10001)]
    assert [(w.line, w.code) for w in result.warnings if w.code != "no_speaker"] == [(4, "long_passage_split")]


def test_split_without_sentence_ends_cuts_at_the_last_space_then_hard() -> None:
    limit = 10
    assert split_long("aaaa bbbb cccc", limit) == ["aaaa bbbb", "cccc"]
    assert split_long("a" * 25, limit) == ["a" * 10, "a" * 10, "a" * 5]
    assert split_long("One. Two three four five.", limit) == ["One.", "Two three", "four five."]


def test_hard_split_does_not_separate_thai_combining_marks() -> None:
    text = "กี" * 8  # 16 code points: a consonant followed by a combining vowel

    pieces = split_long(text, 9)

    assert all(piece[0] != "\u0e35" for piece in pieces)
    assert "".join(pieces) == text
    assert pieces[0] == "กี" * 4


def test_split_without_times_keeps_the_start_on_the_first_piece() -> None:
    text = "word " * 2100 + "end"

    result = parse(f"[00:00:07] Alex: {text}".encode(), "a.txt")

    assert [(p.speaker, p.start_ms, p.end_ms) for p in result.passages] == [("Alex", 7000, None), ("Alex", None, None)]


# --- Random input ------------------------------------------------------------------

_ALPHABET = [
    "WEBVTT\n",
    "\n",
    "\r\n",
    "\r",
    " --> ",
    "-->",
    "00:00:01.000",
    "99:99:99,999",
    "-1:00",
    "1\n",
    "<v Alex>",
    "</v>",
    "<i>",
    "<c.x",
    ">",
    "<",
    "&amp;",
    "&#0;",
    "&#x110000;",
    "Alex: ",
    "[Priya] 00:01:02\n",
    "[00:00:05] ",
    "(1:02) ",
    "Note: ",
    "สวัสดี",
    "‮",
    "\x00",
    "﻿",
    "{",
    "}",
    "[",
    "]",
    '"segments"',
    '"passages"',
    ":",
    ",",
    '"text"',
    '"start"',
    "1e309",
    "1e306",
    "9" * 400,
    "\\ud800",
    "\u200b",
    "<<<<<<<<<<i>i>i>i>i>i>i>i>i>i>",
    "<s>",
    "<i/>",
    "NaN",
    "null",
    "true",
    "-0.5",
    "x" * 50,
]


def _garbage(seed: int) -> bytes:
    rng = random.Random(seed)
    if seed % 4 == 0:
        return rng.randbytes(rng.randint(0, 3000))
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 400))).encode("utf-8", "surrogatepass")


def _assert_well_formed(result: ParseResult) -> None:
    if result.errors:
        assert result.passages == ()
        assert all(e.code in FATAL_CODES for e in result.errors)
        return
    assert all(w.code not in FATAL_CODES for w in result.warnings)
    assert result.passages
    for index, passage in enumerate(result.passages, start=1):
        assert passage.position == index
        assert passage.text and passage.text == passage.text.strip()
        assert len(passage.text) <= TRANSCRIPT_MAX_PASSAGE_CHARS
        cue_tags = _CUE_TAGS.get(result.format or "")
        assert cue_tags is None or not cue_tags.search(passage.text)
        assert not _INVISIBLE.search(passage.text)
        passage.text.encode("utf-8")
        if passage.start_ms is not None and passage.end_ms is not None:
            assert 0 <= passage.start_ms <= passage.end_ms
        if passage.speaker is not None:
            assert 0 < len(passage.speaker) <= 200
            assert not _INVISIBLE.search(passage.speaker)
            passage.speaker.encode("utf-8")


@pytest.mark.parametrize("seed", range(400))
@pytest.mark.parametrize("filename", [None, "a.vtt", "a.srt", "a.json", "a.txt"])
def test_random_input_never_raises(seed: int, filename: str | None) -> None:
    content = _garbage(seed)

    result = parse(content, filename)

    _assert_well_formed(result)


@pytest.mark.parametrize("format", FORMATS)
@pytest.mark.parametrize("seed", range(100))
def test_random_input_with_an_explicit_format_never_raises(seed: int, format: str) -> None:
    result = parse(_garbage(seed + 10_000), "x", format)

    _assert_well_formed(result)


def test_parse_is_deterministic() -> None:
    for seed in range(50):
        content = _garbage(seed + 20_000)
        assert parse(content, "a.vtt") == parse(content, "a.vtt")


def test_pathological_regex_input_is_fast() -> None:
    hostile = [
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + b"<v" + b" " * 1_000_000,
        b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n" + b"<c." * 300_000,
        b"Alex" + b" " * 2_000_000 + b"x",
        b"[" + b"a" * 1_000_000 + b"] 00:00:01\n",
        b"1\n" + b"0:" * 1_000_000 + b"\n",
        b"\xef\xbb\xbf" + b"{\\" * 1_000_000,
    ]
    for content in hostile:
        started = time.monotonic()
        _assert_well_formed(parse(content, "a.srt"))
        _assert_well_formed(parse(content, "a.vtt"))
        _assert_well_formed(parse(content, "a.txt"))
        assert time.monotonic() - started < 10


# --- Round trip ----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["teams.vtt", "crlf_bom.srt", "whisperx.json", "plain.txt", "canonical.json"])
def test_canonical_round_trip(name: str) -> None:
    first = parse((FIXTURES / name).read_bytes(), name)
    serialised = to_canonical_json(first.passages)
    second = parse(serialised.encode(), None)
    again = parse(to_canonical_json(second.passages).encode(), "a.json")

    assert second.format == "specivo_json"
    assert [(p.speaker, p.start_ms, p.end_ms, p.text) for p in second.passages] == [
        (p.speaker, p.start_ms, p.end_ms, p.text) for p in first.passages
    ]
    assert again.passages == second.passages
    assert json.loads(serialised)["version"] == 1
