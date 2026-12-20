"""Which uploads a meeting takes as its recording: sniffed from the first bytes, never from the name or header."""

from __future__ import annotations

import pytest

from specivo.services.meeting_media_types import ALLOWED_MEDIA_TYPES, EXTENSIONS, served_as, sniff
from tests.fixtures import meeting_media as samples

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("content", "declared", "expected"),
    [
        pytest.param(samples.mp3(), "audio/mpeg", "audio/mpeg", id="mp3-id3"),
        pytest.param(samples.mp3(id3=False), None, "audio/mpeg", id="mp3-frames"),
        pytest.param(samples.mp4(b"M4A "), "audio/mp4", "audio/mp4", id="m4a-audio-header"),
        pytest.param(samples.mp4(b"M4A "), "video/mp4", "audio/mp4", id="m4a-video-header"),
        pytest.param(samples.mp4(b"isom"), "video/mp4", "video/mp4", id="isom-video-header"),
        pytest.param(samples.mp4(b"mp42"), None, "video/mp4", id="mp42-no-header"),
        pytest.param(samples.mp4(b"isom"), "audio/mp4", "audio/mp4", id="isom-audio-header"),
        pytest.param(samples.ogg(), "audio/ogg", "audio/ogg", id="ogg"),
        pytest.param(samples.wav(), "audio/x-wav", "audio/wav", id="wav"),
        pytest.param(samples.ebml(b"webm"), "video/webm", "video/webm", id="webm-video"),
        pytest.param(samples.ebml(b"webm"), "audio/webm; codecs=opus", "audio/webm", id="webm-opus"),
        pytest.param(samples.mp3_html_polyglot(), "text/html", "audio/mpeg", id="mp3-html-header"),
    ],
)
def test_each_allowed_container_is_recognised(content: bytes, declared: str | None, expected: str) -> None:
    assert sniff(content, declared) == expected
    assert expected in ALLOWED_MEDIA_TYPES


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(samples.pdf(), id="pdf"),
        pytest.param(samples.html_then_mp3(), id="html-first"),
        pytest.param(samples.ebml(b"matroska"), id="matroska"),
        pytest.param(samples.mp4(b"qt  "), id="quicktime"),
        pytest.param(samples.mp4(b"3gp4"), id="3gpp"),
        pytest.param(b"\xff\xf1\x50\x80\x02\x1f\xfc" + b"\x00" * 64, id="adts-aac"),
        pytest.param(b"\xff\xfb\xf0\x64" + b"\x00" * 64, id="mp3-bad-bitrate"),
        pytest.param(b"RIFF\x24\x00\x00\x00AVI LIST", id="avi"),
        pytest.param(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, id="png"),
        pytest.param(b"", id="empty"),
    ],
)
def test_other_files_are_refused_whatever_they_claim(content: bytes) -> None:
    assert sniff(content, "audio/mpeg") is None


def test_every_allowed_type_has_an_extension() -> None:
    assert set(EXTENSIONS) == ALLOWED_MEDIA_TYPES


def test_a_recording_is_served_inline_only_as_an_allowed_media_type() -> None:
    assert served_as("Meeting", "audio/mpeg") == ("audio/mpeg", "inline")
    # Only after a bug or a hand edit: never inline, never as the stored type.
    assert served_as("Meeting", "text/html") == ("application/octet-stream", "attachment")
    # Other files keep their stored type and are always downloads.
    assert served_as("Issue", "text/plain") == ("text/plain", "attachment")
    assert served_as("Issue", "audio/mpeg") == ("audio/mpeg", "attachment")
