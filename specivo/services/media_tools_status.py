"""What the media worker found at its start (ffprobe, ffmpeg and their versions), for the admin dashboard.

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
    """The media worker's last report: whether it found ffprobe and ffmpeg, their versions, and when it said so."""

    ffprobe_found: bool
    ffprobe_version: str | None
    reported_at: datetime | None
    ffmpeg_found: bool = False
    ffmpeg_version: str | None = None


#: The most of the report read back: the media worker writes it and is not trusted (a real one is 300 bytes).
MAX_REPORT_BYTES = 4096


def parse_report(raw: str | bytes | None) -> MediaToolsStatus | None:
    """The report as stored, or None when there is none, it is too large or it does not read."""
    if not raw or len(raw) > MAX_REPORT_BYTES:
        return None
    try:
        data = json.loads(raw)
        ffprobe = data["ffprobe"]
        ffmpeg = data.get("ffmpeg") or {}
        version = ffprobe.get("version")
        converter = ffmpeg.get("version")
        reported = data.get("reported_at")
        return MediaToolsStatus(
            ffprobe_found=bool(ffprobe.get("found")),
            ffprobe_version=str(version)[:80] if version else None,
            reported_at=datetime.fromisoformat(reported) if isinstance(reported, str) else None,
            ffmpeg_found=bool(ffmpeg.get("found")),
            ffmpeg_version=str(converter)[:80] if converter else None,
        )
    except ValueError, TypeError, KeyError, AttributeError, RecursionError:
        return None


async def media_tools_status() -> MediaToolsStatus | None:
    """The media worker's last report; None when no media worker has reported or Valkey cannot be read."""
    from specivo.core.redis import get_redis

    try:
        raw = await (await get_redis()).getrange(TOOLS_REPORT_KEY, 0, MAX_REPORT_BYTES)
    except Exception as exc:  # noqa: BLE001 - a status card must not fail the page
        logger.warning("Admin dashboard: could not read the media tools report (%s)", type(exc).__name__)
        return None
    return parse_report(raw)


#: Probes waiting in the media queue past which no more are queued (nothing may be reading it).
MAX_BACKLOG = 200


def media_worker_ready(redis_url: str, queue: str) -> bool:
    """Whether a media worker reported lately and its queue is not backed up; False when Valkey cannot be read.

    Checked before a probe is queued, so probes do not pile up in a queue
    that nothing reads (an install without the media worker): they stay
    ``pending`` until one reports, and the sweep queues them then.
    """
    import redis

    try:
        client = redis.Redis.from_url(redis_url)
        try:
            return bool(client.exists(TOOLS_REPORT_KEY)) and int(client.llen(queue)) < MAX_BACKLOG
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001 - a broker that is down: queue nothing, the sweep tries again
        logger.warning("Could not check for the media worker (%s)", type(exc).__name__)
        return False


def converter_unavailable(redis_url: str, queue: str) -> str | None:
    """Why no conversion can be queued now, or None when a media worker with ffmpeg reported lately.

    ``no_media_worker`` (no fresh report, or Valkey cannot be read),
    ``ffmpeg_not_found`` (the worker has no ffmpeg) or ``busy`` (the media
    queue is backed up). Checked before a conversion is queued: without a
    converter the recording is ``unavailable`` (nothing plays), and the sweep tries again.
    """
    import redis

    try:
        client = redis.Redis.from_url(redis_url)
        try:
            raw = client.getrange(TOOLS_REPORT_KEY, 0, MAX_REPORT_BYTES)
            backlog = int(client.llen(queue))
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001 - a broker that is down: queue nothing, the sweep tries again
        logger.warning("Could not check for the media worker (%s)", type(exc).__name__)
        return "no_media_worker"
    status = parse_report(raw)
    if status is None:
        return "no_media_worker"
    if not status.ffmpeg_found:
        return "ffmpeg_not_found"
    return "busy" if backlog >= MAX_BACKLOG else None
