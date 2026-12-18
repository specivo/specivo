"""Small pieces of serving a meeting's recording: where a request starts reading, and the URLs a meeting names."""

from __future__ import annotations

import pytest
from starlette.responses import FileResponse

from specivo.core import app_url
from specivo.core.http_ranges import bytes_sent
from specivo.services import meeting_media_store
from specivo.services.meeting_media_files import DOWNLOAD_POLICY, PARTIAL_POLICY, PLAYED_POLICY, SPREAD_POLICY

pytestmark = [pytest.mark.unit]


SIZE = 1000


@pytest.mark.parametrize(
    ("header", "if_range", "from_start"),
    [
        (None, None, True),
        ("bytes=0-", None, True),
        ("bytes=0-99", None, True),
        ("BYTES = 0-99", None, True),  # case and spacing as Starlette reads them
        ("bytes= 0 - 99 ", None, True),
        ("bytes=00-9", None, True),
        ("bytes=5-9,0-4", None, True),  # byte 0 in a later part
        ("bytes=100-199,x-y,0-9", None, True),  # unreadable parts are skipped
        (f"bytes=-{SIZE}", None, True),  # a suffix range that reaches the start
        (f"bytes=-{SIZE * 5}", None, True),
        # More ranges than Starlette serves apart: the whole file.
        ("bytes=" + ",".join(f"{n * 3}-{n * 3 + 1}" for n in range(1, FileResponse.max_ranges + 2)), None, True),
        ("bytes=1-", None, False),
        ("bytes=100-199,500-599", None, False),
        ("bytes=-500", None, False),  # the end of the file (an MP4 index), not the start
        ("bytes=5000-", None, False),  # 416
        ("bytes=20-10", None, False),  # 400
        ("items=0-9", None, False),  # 400: not a byte range
        ("bytes=x-1", None, False),  # 400: nothing readable
        ("bytes=100-199", '"some-etag"', True),  # If-Range may answer with the whole file
    ],
)
def test_which_bytes_an_answer_carries(header: str | None, if_range: str | None, from_start: bool) -> None:
    sent = bytes_sent(header, if_range, SIZE)
    assert (sent == "from_start") is from_start
    refused = header is not None and if_range is None and sent == "nothing"
    assert refused == (header in ("bytes=5000-", "bytes=20-10", "items=0-9", "bytes=x-1"))


def test_it_agrees_with_what_starlette_serves() -> None:
    """For every header above that Starlette serves, it says True exactly when the sent ranges hold byte 0."""
    from starlette.responses import MalformedRangeHeader, RangeNotSatisfiable

    for header in ("bytes=5-9,0-4", f"bytes=-{SIZE}", "bytes=1-", " bytes = 0-0", "bytes=-1"):
        try:
            ranges = FileResponse._parse_range_header(header, SIZE)
        except MalformedRangeHeader, RangeNotSatisfiable:
            ranges = None
        expected = "nothing" if ranges is None else "from_start" if not ranges or ranges[0][0] == 0 else "later_bytes"
        assert bytes_sent(header, None, SIZE) == expected, header


def test_the_urls_are_under_the_instance_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    assert meeting_media_store.stream_url("ACME", 7) == "/api/v1/projects/ACME/meetings/7/media/stream/"
    assert meeting_media_store.download_url("ACME", 7) == "/api/v1/projects/ACME/meetings/7/media/download/"
    monkeypatch.setattr(app_url, "base_path", lambda settings=None: "/hidden")
    assert meeting_media_store.stream_url("ACME", 7) == "/hidden/api/v1/projects/ACME/meetings/7/media/stream/"
    assert meeting_media_store.download_url("ACME", 7) == "/hidden/api/v1/projects/ACME/meetings/7/media/download/"


def test_the_recording_policies() -> None:
    assert PLAYED_POLICY.window == 3600 and not PLAYED_POLICY.count and PLAYED_POLICY.local_fallback
    assert DOWNLOAD_POLICY.window == 60 and DOWNLOAD_POLICY.count and DOWNLOAD_POLICY.local_fallback
    assert PARTIAL_POLICY.window == 3600 and PARTIAL_POLICY.count and PARTIAL_POLICY.local_fallback
    assert SPREAD_POLICY.window == 3600 and SPREAD_POLICY.count and not SPREAD_POLICY.local_fallback
