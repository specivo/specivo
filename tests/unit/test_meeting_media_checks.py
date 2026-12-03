"""Transcript length warnings, the not-playable reason and the date hint of a meeting's recording (pure)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.models.meeting import Meeting
from specivo.services.meeting_media_checks import (
    LONGER,
    MUCH_SHORTER,
    length_warnings,
    media_checks,
    probe_error,
    stored_probe,
)

pytestmark = pytest.mark.unit

START = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


def _codes(end: int | None, duration: int | None) -> list[str]:
    return [w.code for w in length_warnings(end, duration)]


def test_a_transcript_70_s_long_on_a_60_s_recording_warns() -> None:
    warnings = length_warnings(70_000, 60_000)
    assert [w.code for w in warnings] == [LONGER]
    assert (warnings[0].transcript_end_ms, warnings[0].media_duration_ms) == (70_000, 60_000)
    assert warnings[0].message


def test_two_seconds_past_the_end_is_fine() -> None:
    assert _codes(62_000, 60_000) == []


@pytest.mark.parametrize(
    ("end", "duration", "codes"),
    [
        # Short recordings: the 5 s floor.
        (65_000, 60_000, []),  # exactly at the threshold
        (65_001, 60_000, [LONGER]),  # just over
        # Long recordings: 2 % (an hour: 72 s).
        (3_600_000 + 72_000, 3_600_000, []),
        (3_600_000 + 72_001, 3_600_000, [LONGER]),
        # Much shorter: under half.
        (30_000, 60_000, []),  # exactly half
        (29_999, 60_000, [MUCH_SHORTER]),
        # Nothing to compare.
        (None, 60_000, []),
        (70_000, None, []),
        (70_000, 0, []),
    ],
)
def test_thresholds(end: int | None, duration: int | None, codes: list[str]) -> None:
    assert _codes(end, duration) == codes


def _meeting(**fields: object) -> Meeting:
    values: dict[str, object] = {
        "starts_at": START,
        "media_probe_status": "ok",
        "media_duration_ms": 60_000,
        "media_playable": "yes",
        "media_probe": {"container": "mp3", "streams": [{"type": "audio", "codec": "mp3"}]},
        "media_offset_ms": None,
    }
    values.update(fields)
    return Meeting(**values)


def test_the_offset_moves_the_transcript_into_recording_time() -> None:
    # Passage time 0 is 10 s into the recording: a transcript ending at 52 s ends at 62 s of the recording.
    assert media_checks(_meeting(media_offset_ms=10_000), 52_000).warnings == []
    assert [w.code for w in media_checks(_meeting(media_offset_ms=20_000), 52_000).warnings] == [LONGER]


def test_no_duration_means_no_warning_and_no_error() -> None:
    checks = media_checks(_meeting(media_probe_status="pending", media_duration_ms=None, media_probe=None), 90_000)
    assert checks.warnings == [] and checks.unplayable_reason is None and checks.suggested_starts_at is None


def test_the_reason_when_not_playable() -> None:
    meeting = _meeting(
        media_playable="no",
        media_probe={
            "container": "mp4",
            "streams": [{"type": "video", "codec": "hevc"}, {"type": "audio", "codec": "aac"}],
        },
    )
    assert media_checks(meeting, None).unplayable_reason == "HEVC video in MP4 is not playable in most browsers."
    assert media_checks(_meeting(), None).unplayable_reason is None


def test_the_recording_time_is_suggested_when_it_differs_from_the_start() -> None:
    probe = {
        "container": "mp3",
        "streams": [{"type": "audio", "codec": "mp3"}],
        "creation_time": "2026-11-21T14:00:00+00:00",
    }
    assert media_checks(_meeting(media_probe=probe), None).suggested_starts_at == datetime(2026, 11, 21, 14, tzinfo=UTC)
    same = {**probe, "creation_time": START.isoformat()}
    assert media_checks(_meeting(media_probe=same), None).suggested_starts_at is None


def test_stored_data_that_does_not_validate_is_ignored() -> None:
    assert stored_probe(_meeting(media_probe={"container": "mp3", "unexpected": 1})) is None
    assert stored_probe(_meeting(media_probe_status="failed")) is None


def test_the_probe_error_shows_only_for_failed_or_unavailable() -> None:
    assert probe_error(_meeting(media_probe_status="failed", media_probe={"error": "timeout"})) == "timeout"
    assert probe_error(_meeting(media_probe_status="unavailable", media_probe={"error": "ffprobe_not_found"}))
    assert probe_error(_meeting()) is None
