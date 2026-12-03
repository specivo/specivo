"""Small pieces of serving a meeting's recording: where a request starts reading, and the URLs a meeting names."""

from __future__ import annotations

import pytest

from specivo.api.file_responses import starts_at_zero
from specivo.core import app_url
from specivo.services import meeting_media_store
from specivo.services.meeting_media_files import PLAYED_POLICY, PLAYED_START_POLICY

pytestmark = [pytest.mark.unit]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, True),
        ("bytes=0-", True),
        ("bytes=0-99", True),
        ("bytes= 0-99", True),
        ("bytes=0-9,100-199", True),
        ("bytes=00-9", True),
        ("bytes=1-", False),
        ("bytes=100-199,0-9", False),
        ("bytes=-500", False),  # a suffix range: the end of the file (an MP4 index), not a start
        ("items=0-9", False),  # not a byte range: Starlette refuses it (400), nothing is sent
        ("bytes=x-1", False),
    ],
)
def test_where_a_request_starts_reading(header: str | None, expected: bool) -> None:
    assert starts_at_zero(header) is expected


def test_the_urls_are_under_the_instance_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    assert meeting_media_store.stream_url("ACME", 7) == "/api/v1/projects/ACME/meetings/7/media/stream/"
    assert meeting_media_store.download_url("ACME", 7) == "/api/v1/projects/ACME/meetings/7/media/download/"
    monkeypatch.setattr(app_url, "base_path", lambda settings=None: "/hidden")
    assert meeting_media_store.stream_url("ACME", 7) == "/hidden/api/v1/projects/ACME/meetings/7/media/stream/"
    assert meeting_media_store.download_url("ACME", 7) == "/hidden/api/v1/projects/ACME/meetings/7/media/download/"


def test_the_played_policies_share_their_window_and_differ_only_without_valkey() -> None:
    assert PLAYED_POLICY.window == PLAYED_START_POLICY.window == 3600
    assert not PLAYED_POLICY.count and not PLAYED_START_POLICY.count
    assert PLAYED_POLICY.fail_open is False and PLAYED_START_POLICY.fail_open is True
