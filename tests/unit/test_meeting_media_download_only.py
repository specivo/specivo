"""Which recordings are download only: those whose probe crashed ffprobe, and no others."""

from __future__ import annotations

from typing import Any

import pytest

from specivo.models.meeting import Meeting
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_media_checks import media_checks

pytestmark = pytest.mark.unit


def _meeting(status: str | None, probe: Any, playable: str | None = "unknown") -> Meeting:
    return Meeting(media_probe_status=status, media_probe=probe, media_playable=playable, media_attachment_id=1)


@pytest.mark.parametrize(
    ("status", "probe", "expected"),
    [
        ("failed", {"error": "ffprobe_crashed", "attempts": 1}, True),
        ("failed", {"error": "ffprobe_killed", "attempts": 1}, False),
        ("failed", {"error": "gave_up", "attempts": 5}, False),
        ("unavailable", {"error": "ffprobe_crashed"}, False),
        ("pending", {"attempts": 1}, False),
        ("ok", {"container": "mp3"}, False),
        (None, None, False),
        ("failed", None, False),
        ("failed", ["ffprobe_crashed"], False),
        # Probed again after a crash: download only until a probe succeeds.
        ("pending", {"attempts": 0, "download_only": True}, True),
        ("failed", {"error": "timeout", "attempts": 1, "download_only": True}, True),
        ("unavailable", {"error": "ffprobe_not_found", "download_only": True}, True),
        ("pending", {"attempts": 0, "download_only": "yes"}, False),
    ],
)
def test_only_a_crashed_probe_makes_a_recording_download_only(status: str | None, probe: Any, expected: bool) -> None:
    assert download_only(_meeting(status, probe)) is expected


def test_the_checks_give_the_reason_for_a_download_only_recording() -> None:
    checks = media_checks(_meeting("failed", {"error": "ffprobe_crashed"}), None)
    assert checks.download_only is True
    assert checks.unplayable_reason == "The recording could not be checked safely, so it can only be downloaded."
    other = media_checks(_meeting("failed", {"error": "timeout"}), None)
    assert other.download_only is False and other.unplayable_reason is None
