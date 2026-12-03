"""Which bytes a file response sends for a request's ``Range``, decided by the parser that serves them.

Routes that count a download once (``meeting_media_downloaded``) need to know
whether a request receives the file's first byte. A parser of our own would
differ from the one that serves the bytes, and every difference would be a
way to fetch the file without the row (a suffix range reaching the start,
byte 0 in a later part of a multi-range header, odd spacing or case, more
ranges than Starlette serves apart). So this asks Starlette's own
``FileResponse`` parser, with the file's size.
"""

from __future__ import annotations

from typing import Literal

from starlette.responses import FileResponse, MalformedRangeHeader, RangeNotSatisfiable

#: What a ``GET`` is answered with: bytes from the file's first one, only later bytes, or none (400, 416).
Sent = Literal["from_start", "later_bytes", "nothing"]


def bytes_sent(range_header: str | None, if_range: str | None, file_size: int) -> Sent:
    """Which bytes of a file a ``GET`` with these headers is answered with, by Starlette's own parser.

    - No ``Range``: the whole file (``from_start``).
    - ``If-Range`` present: the whole file when it does not match, which only
      the response knows; ``from_start``, so the answer errs towards the
      download row.
    - A header Starlette refuses (400 malformed, 416 outside the file):
      ``nothing`` is sent.
    - Otherwise the ranges Starlette resolves (suffix ranges made absolute,
      overlapping ones merged and sorted; more than ``max_ranges`` serve the
      whole file): ``from_start`` when one starts at byte 0, else
      ``later_bytes``.
    """
    if range_header is None or if_range is not None:
        return "from_start"
    try:
        ranges = FileResponse._parse_range_header(range_header, file_size)
    except MalformedRangeHeader, RangeNotSatisfiable:
        return "nothing"
    return "from_start" if not ranges or any(start == 0 for start, _ in ranges) else "later_bytes"
