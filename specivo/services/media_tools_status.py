"""What the media worker found at its start (ffprobe and its version), for the admin dashboard.

The media worker writes its report to Valkey when it starts
(``specivo.tasks.media``); the api reads it here. The api's own view of the
binary would not do: the probes run in the media worker, which may be a
different container or host.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime

from specivo.core.media_tools import TOOLS_REPORT_KEY

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MediaToolsStatus:
    """The media worker's last report: whether it found ffprobe, its version, and when it said so."""

    ffprobe_found: bool
    ffprobe_version: str | None
    reported_at: datetime | None


def parse_report(raw: str | bytes | None) -> MediaToolsStatus | None:
    """The report as stored, or None when there is none or it does not read."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        ffprobe = data["ffprobe"]
        version = ffprobe.get("version")
        reported = data.get("reported_at")
        return MediaToolsStatus(
            ffprobe_found=bool(ffprobe.get("found")),
            ffprobe_version=str(version)[:80] if version else None,
            reported_at=datetime.fromisoformat(reported) if isinstance(reported, str) else None,
        )
    except ValueError, TypeError, KeyError, AttributeError:
        return None


async def media_tools_status() -> MediaToolsStatus | None:
    """The media worker's last report; None when no media worker has reported or Valkey cannot be read."""
    from specivo.core.redis import get_redis

    try:
        raw = await (await get_redis()).get(TOOLS_REPORT_KEY)
    except Exception as exc:  # noqa: BLE001 - a status card must not fail the page
        logger.warning("Admin dashboard: could not read the media tools report (%s)", type(exc).__name__)
        return None
    return parse_report(raw)
