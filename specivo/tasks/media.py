"""Tasks that run a native media tool on an uploaded file: the ``MEDIA_QUEUE`` queue only.

They run in the isolated media worker (the ``celery-media`` Compose service),
which has no database URL, no secret key and no route but to Valkey, and sees
the attachments read-only. So a task here takes a stored file's name, works
on the file, and returns plain JSON; storing the result is a task on the
default queue, linked by the caller (``specivo.tasks.meetings``). Nothing here
may import the database or the main settings.

- probe_media_file: ffprobe a stored file (:func:`specivo.services.media_probe.probe_file`).

At start, the worker that consumes the queue logs whether it found ffprobe
and writes what it found to Valkey (:data:`TOOLS_REPORT_KEY`), where the
admin dashboard reads it (``TOOLS_REPORT_KEY``).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from celery.signals import worker_ready

from specivo.tasks import MEDIA_QUEUE, celery_app

logger = logging.getLogger(__name__)

#: A stored file's name: ``<uuid4><extension>`` (``meeting_media_store.adopt_file``).
_DISK_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(\.[a-z0-9]{1,5})?")
#: Celery limits of one probe: the probe's own timeout plus room to start and clean up.
_PROBE_SOFT_LIMIT_MARGIN = 15


def media_file(disk_filename: str) -> Path | None:
    """The stored file *disk_filename* in the attachments directory; None for any other name."""
    from specivo.core.media_tools import get_media_tool_settings

    if not _DISK_NAME.fullmatch(disk_filename):
        return None
    return Path(get_media_tool_settings().attachment_upload_dir) / disk_filename


def _probe_limits() -> tuple[int, int]:
    from specivo.core.media_tools import get_media_tool_settings

    soft = get_media_tool_settings().ffprobe_timeout_seconds + _PROBE_SOFT_LIMIT_MARGIN
    return soft, soft + 10


@celery_app.task(soft_time_limit=_probe_limits()[0], time_limit=_probe_limits()[1])
def probe_media_file(disk_filename: str) -> dict[str, Any]:
    """ffprobe the stored file *disk_filename*; the :class:`~specivo.services.media_probe.ProbeResult` as JSON.

    Never raises: a bad name, a missing file or any failure is a ``failed``
    result, so the linked task that stores it always runs.
    """
    from specivo.services.media_probe import ProbeResult, probe_file

    path = media_file(disk_filename)
    try:
        if path is None:
            result = ProbeResult(status="failed", error="invalid_name")
        elif not path.is_file():
            result = ProbeResult(status="failed", error="file_missing")
        else:
            result = probe_file(path)
    except Exception as exc:  # the store task must still run  # noqa: BLE001
        logger.warning("Probing a media file failed: %s", type(exc).__name__)
        result = ProbeResult(status="failed", error=f"probe_error: {type(exc).__name__}")
    return result.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Worker start
# ---------------------------------------------------------------------------


def _consumes_media_queue(consumer: object) -> bool:
    """Whether the starting worker listens on the media queue (False when unknown: the report is optional)."""
    try:
        queues = consumer.task_consumer.queues  # type: ignore[attr-defined]
        return any(queue.name == MEDIA_QUEUE for queue in queues)
    except Exception:  # only decides whether to report  # noqa: BLE001
        return False


def tools_report() -> dict[str, Any]:
    """What this process found: ffprobe's path and version, and when."""
    from specivo.core.media_tools import ffprobe_info

    info = ffprobe_info()
    return {
        "ffprobe": {"found": info.found, "path": info.path, "version": info.version},
        "reported_at": datetime.now(UTC).isoformat(),
    }


@worker_ready.connect
def _report_media_tools(sender: object = None, **_kwargs) -> None:
    """At start of the worker that runs media tools: log what it found, and leave the report in Valkey."""
    if sender is None or not _consumes_media_queue(sender):
        return
    report = tools_report()
    ffprobe = report["ffprobe"]
    if ffprobe["found"]:
        logger.info("Media tools: ffprobe %s at %s", ffprobe["version"] or "(version unknown)", ffprobe["path"])
    else:
        logger.warning("Media tools: ffprobe not found (FFPROBE_PATH or PATH); media metadata will be unavailable")
    try:
        import redis

        from specivo.core.media_tools import TOOLS_REPORT_KEY

        client = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
        try:
            client.set(TOOLS_REPORT_KEY, json.dumps(report))
        finally:
            client.close()
    except Exception as exc:  # a status report must not stop the worker  # noqa: BLE001
        logger.info("Could not leave the media tools report in Valkey: %s", type(exc).__name__)
