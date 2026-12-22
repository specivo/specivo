"""Tasks that run a native media tool on an uploaded file: the ``MEDIA_QUEUE`` queue only.

They run in the isolated media worker (the ``celery-media`` Compose service),
which has no database URL and no secret key, sees the attachments read-only,
and reaches only Valkey, as an ACL user that may touch its own queue and the
``media:*`` keys and nothing else
(:func:`specivo.core.media_tools.media_acl_rules`). It cannot push to another
queue, so it cannot make a main worker run anything: a task here takes a
stored file's name, works on the file, and leaves its result as JSON under
``media:result:<task id>``; a task on the default queue collects it
(``specivo.tasks.meetings.collect_meeting_media_probe``) and validates it
before storing anything. Nothing here may import the database or the main
settings.

- probe_media_file: ffprobe a stored file (:func:`specivo.services.media_probe.probe_file`).
- refresh_media_tools_report: hourly (beat), detect ffprobe again and say what the worker found.

The worker that consumes the queue logs at start whether it found ffprobe and
writes what it found to Valkey (``TOOLS_REPORT_KEY``, expiring after
:data:`REPORT_TTL_SECONDS`); the admin dashboard reads it, and the main side
queues probes only while a fresh report shows that a media worker is there.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from celery.signals import worker_ready

from specivo.core.error_text import describe_error
from specivo.core.redis import REDIS_ERRORS
from specivo.tasks import MEDIA_QUEUE, MEDIA_WORKER, celery_app

logger = logging.getLogger(__name__)

#: A stored file's name: ``<uuid4><extension>`` (``meeting_media_store.adopt_file``).
_DISK_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(\.[a-z0-9]{1,5})?")
#: Celery limits of one probe: the probe's own timeout plus room to start and clean up.
_PROBE_SOFT_LIMIT_MARGIN = 15
#: How often beat asks the media worker to report again; mirrored as a literal in ``specivo/tasks/__init__.py``.
REPORT_INTERVAL_SECONDS = 3600
#: A report older than this is gone: no media worker has been there for a while.
REPORT_TTL_SECONDS = 3 * REPORT_INTERVAL_SECONDS
#: Exit code of a media worker started on a queue other than the media queue.
_WRONG_QUEUE_EXIT = 78


@contextmanager
def valkey() -> Iterator[Any]:
    """A short-lived synchronous Valkey client on ``REDIS_URL`` (the media worker's own ACL user there)."""
    import redis

    client = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    try:
        yield client
    finally:
        client.close()


def media_file(disk_filename: str) -> Path | None:
    """The recording *disk_filename* (``<uuid><ext>``) in the recordings directory; None for any other name."""
    from specivo.core.media_tools import get_media_tool_settings

    if not _DISK_NAME.fullmatch(disk_filename):
        return None
    return Path(get_media_tool_settings().media_input_dir) / disk_filename


def _probe_limits() -> tuple[int, int]:
    from specivo.core.media_tools import get_media_tool_settings

    soft = get_media_tool_settings().ffprobe_timeout_seconds + _PROBE_SOFT_LIMIT_MARGIN
    return soft, soft + 10


def probe(disk_filename: str) -> dict[str, Any]:
    """ffprobe the stored file *disk_filename*; the :class:`~specivo.schemas.media_probe.ProbeResult` as JSON.

    Never raises: a bad name, a missing file or any failure is a ``failed``
    result. Outside the isolated media worker it refuses (``unavailable:
    not_isolated``) unless ``MEDIA_ALLOW_UNISOLATED`` is set.
    """
    from specivo.core.media_tools import get_media_tool_settings
    from specivo.schemas.media_probe import ProbeResult
    from specivo.services.media_probe import probe_file

    path = media_file(disk_filename)
    try:
        if not MEDIA_WORKER and not get_media_tool_settings().media_allow_unisolated:
            logger.warning("Media probe refused: not the isolated media worker and MEDIA_ALLOW_UNISOLATED is off")
            result = ProbeResult(status="unavailable", error="not_isolated")
        elif path is None:
            result = ProbeResult(status="failed", error="invalid_name")
        elif not path.is_file():
            result = ProbeResult(status="failed", error="file_missing")
        else:
            result = probe_file(path)
    except Exception as exc:  # noqa: BLE001 - the result must still be written; logged
        logger.warning("Probing a media file failed: %s", describe_error(exc))
        result = ProbeResult(status="failed", error="probe_error")
    return result.model_dump(mode="json")


def write_result(task_id: str, result: dict[str, Any]) -> None:
    """Leave *result* where the collecting task reads it (``media:result:<task id>``), for a day."""
    from specivo.core.media_tools import RESULT_KEY, RESULT_TTL_SECONDS

    with valkey() as client:
        client.set(RESULT_KEY.format(task_id=task_id), json.dumps(result), ex=RESULT_TTL_SECONDS)


@celery_app.task(bind=True, ignore_result=True, soft_time_limit=_probe_limits()[0], time_limit=_probe_limits()[1])
def probe_media_file(self, disk_filename: str) -> dict[str, Any]:
    """ffprobe the stored file *disk_filename* and leave the result under ``media:result:<task id>``."""
    result = probe(disk_filename)
    if self.request.id:
        write_result(self.request.id, result)
    return result


# ---------------------------------------------------------------------------
# The tools report
# ---------------------------------------------------------------------------


def _consumes_media_queue(consumer: object) -> bool:
    """Whether the starting worker listens on the media queue (False when unknown: the report is optional)."""
    try:
        queues = consumer.task_consumer.queues  # type: ignore[attr-defined]
        return any(queue.name == MEDIA_QUEUE for queue in queues)
    except AttributeError, TypeError:  # not a consumer we know: the report is optional
        return False


def _other_queues(consumer: object) -> list[str]:
    """The queues besides the media queue the starting worker listens on (empty when unknown)."""
    try:
        return sorted(q.name for q in consumer.task_consumer.queues if q.name != MEDIA_QUEUE)  # type: ignore[attr-defined]
    except AttributeError, TypeError:  # not a consumer we know
        return []


def tools_report(*, redetect: bool = False) -> dict[str, Any]:
    """What this process found: ffprobe's path and version, and when; *redetect* checks again first."""
    from specivo.core.media_tools import ffprobe_info, redetect_ffprobe

    info = redetect_ffprobe() if redetect else ffprobe_info()
    return {
        "ffprobe": {"found": info.found, "path": info.path, "version": info.version},
        "reported_at": datetime.now(UTC).isoformat(),
    }


def leave_report(*, redetect: bool = False) -> dict[str, Any]:
    """Write :func:`tools_report` to Valkey, expiring after :data:`REPORT_TTL_SECONDS`; the report."""
    from specivo.core.media_tools import TOOLS_REPORT_KEY

    report = tools_report(redetect=redetect)
    try:
        with valkey() as client:
            client.set(TOOLS_REPORT_KEY, json.dumps(report), ex=REPORT_TTL_SECONDS)
    except REDIS_ERRORS as exc:  # a status report must not stop the worker
        logger.info("Could not leave the media tools report in Valkey: %s", describe_error(exc))
    return report


@celery_app.task(ignore_result=True, soft_time_limit=30, time_limit=40)
def refresh_media_tools_report() -> None:
    """Detect ffprobe again and say what the media worker found, so the report stays fresh while it runs."""
    leave_report(redetect=True)


@worker_ready.connect
def _report_media_tools(sender: object = None, **_kwargs) -> None:
    """At start of the worker that runs media tools: log what it found and leave the report in Valkey.

    The isolated media worker (``SPECIVO_MEDIA_WORKER=1``) stops at once when
    it was started on any other queue: it has no database or secrets for
    their tasks.
    """
    if MEDIA_WORKER and sender is not None and _other_queues(sender):
        logger.error(
            "The media worker must consume only the %r queue, not %s; stopping", MEDIA_QUEUE, _other_queues(sender)
        )
        os._exit(_WRONG_QUEUE_EXIT)
    if sender is None or not _consumes_media_queue(sender):
        return
    ffprobe = leave_report()["ffprobe"]
    if ffprobe["found"]:
        logger.info("Media tools: ffprobe %s at %s", ffprobe["version"] or "(version unknown)", ffprobe["path"])
    else:
        logger.warning("Media tools: ffprobe not found (FFPROBE_PATH or PATH); media metadata will be unavailable")
    _log_sandbox()


def _log_sandbox() -> None:
    """Say at start whether ffprobe can run in its sandbox (seccomp, Landlock, prlimit)."""
    from specivo.core.media_sandbox import landlock_abi
    from specivo.core.media_tools import get_media_tool_settings, sandbox_problem

    problem = sandbox_problem()
    if problem is None:
        # Landlock ABI 3 and later also handles truncation, 4 TCP, 6 signal scoping (seccomp covers these too).
        logger.info("Media tools: ffprobe runs sandboxed (seccomp, Landlock ABI %d, prlimit)", landlock_abi())
    elif get_media_tool_settings().media_allow_unsandboxed:
        logger.warning("Media tools: no sandbox here (%s); MEDIA_ALLOW_UNSANDBOXED runs ffprobe without it", problem)
    else:
        logger.error("Media tools: ffprobe cannot be sandboxed here (%s); probes will be sandbox_unavailable", problem)
