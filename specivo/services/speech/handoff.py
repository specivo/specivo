"""Where a speech service event goes once Specivo trusts it: a Celery task named per event type.

The webhook receiver and the polling fallback both end here, so a feature that
acts on results (importing a transcript, storing a playback copy) plugs in at
one place: :func:`register_handler` names the Celery task for an event type.
Until a feature does, a known event type has no task (``None``) and is dropped
after it was verified; an event type this registry does not know (the service
adds types inside ``/v1``) is logged and dropped as well. Either way the
receiver answers 204, as the service's contract asks.

The task gets one argument, :meth:`HandOff.message`: the event type and id,
where it came from (``webhook`` or ``poll``) and the event's ``data`` (for a
job event the job resource, which carries ids, status and ``client_ref``,
never content). It looks up its own rows by the service's job id or the
``client_ref`` it sent.

**Once per final job.** A job's end can arrive twice: as a webhook and by a
poll, or as a webhook delivered again (a redelivery keeps its ``webhook-id``;
the receiver drops an id it saw in the last 24 hours, and this claim drops a
job's end handed off in the last 48 hours, whatever the id). A job event whose job is final (``succeeded``, ``failed``,
``cancelled``) is queued only by the first to claim the job in Valkey
(:data:`FINAL_CLAIM_PREFIX`, kept :data:`FINAL_CLAIM_TTL_SECONDS`); the others
are dropped as ``duplicate``. A task that could not be queued gives the claim
back, so a retry of the event can still hand it off.

This module never imports a transcript parser or any result handling.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from specivo.core.error_text import describe_error
from specivo.core.redis import REDIS_ERRORS, get_redis

logger = logging.getLogger(__name__)

#: The job events Specivo subscribes to when it registers its webhook endpoint.
JOB_EVENTS: tuple[str, ...] = ("job.succeeded", "job.failed", "job.cancelled")
FINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
#: Every event type of ``/v1`` this registry knows; the value is the Celery task that takes it, or None.
_DEFAULT_HANDLERS: dict[str, str | None] = dict.fromkeys(
    (*JOB_EVENTS, "job.deleted", "file.expiring", "file.deleted", "transcript.deleted", "ping"), None
)
_handlers: dict[str, str | None] = dict(_DEFAULT_HANDLERS)

FINAL_CLAIM_PREFIX = "speech:job-final:"
#: Longer than the service retries a webhook (about 21 hours) and than polling runs (24 hours).
FINAL_CLAIM_TTL_SECONDS = 48 * 3600

_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z_]{0,30}(?:\.[a-z][a-z_]{0,30}){0,2}$")
_TASK_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,200}$")
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")


class Outcome(StrEnum):
    """What :func:`hand_off` did with an event."""

    QUEUED = "queued"
    NO_HANDLER = "no_handler"
    UNKNOWN_EVENT = "unknown_event"
    DUPLICATE = "duplicate"


class HandOffError(Exception):
    """The task could not be queued (the broker did not take it); the event should be retried."""


@dataclass(frozen=True, slots=True)
class HandOff:
    """One event on its way to its task."""

    event_type: str
    event_id: str
    source: Literal["webhook", "poll"]
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def job(self) -> dict[str, Any] | None:
        job = self.data.get("job")
        return job if isinstance(job, dict) else None

    def final_job_id(self) -> str | None:
        """The job's id when this is a job event whose job has ended, else None."""
        job = self.job
        if not self.event_type.startswith("job.") or job is None or job.get("status") not in FINAL_STATUSES:
            return None
        job_id = job.get("id")
        return job_id if isinstance(job_id, str) and _JOB_ID_RE.fullmatch(job_id) else None

    def message(self) -> dict[str, Any]:
        """The task's only argument (JSON)."""
        return {"event_type": self.event_type, "event_id": self.event_id, "source": self.source, "data": self.data}


def register_handler(event_type: str, task_name: str | None) -> None:
    """Name the Celery task that takes *event_type* (None: verified and dropped)."""
    if not _EVENT_TYPE_RE.fullmatch(event_type):
        raise ValueError(f"not an event type: {event_type!r}")
    if task_name is not None and not _TASK_NAME_RE.fullmatch(task_name):
        raise ValueError(f"not a task name: {task_name!r}")
    _handlers[event_type] = task_name


def handlers() -> dict[str, str | None]:
    """A copy of the registry."""
    return dict(_handlers)


@contextmanager
def override(mapping: Mapping[str, str | None]) -> Iterator[None]:
    """Replace the registry for a test (or a plugin's own tests); restored on exit."""
    saved = dict(_handlers)
    _handlers.clear()
    _handlers.update(mapping)
    try:
        yield
    finally:
        _handlers.clear()
        _handlers.update(saved)


async def _claim_final(job_id: str) -> bool:
    """Whether this hand-off is the first for the job's end; raises :class:`HandOffError` without Valkey."""
    try:
        redis = await get_redis()
        return bool(await redis.set(f"{FINAL_CLAIM_PREFIX}{job_id}", "1", nx=True, ex=FINAL_CLAIM_TTL_SECONDS))
    except REDIS_ERRORS as exc:
        raise HandOffError(f"cannot claim the job's result ({describe_error(exc)})") from None


async def _release_final(job_id: str) -> None:
    try:
        redis = await get_redis()
        await redis.delete(f"{FINAL_CLAIM_PREFIX}{job_id}")
    except REDIS_ERRORS as exc:
        logger.warning("Speech hand-off: could not give back the claim of job %s: %s", job_id, describe_error(exc))


async def is_final_claimed(job_id: str) -> bool:
    """Whether a final event of the job was handed off already (False when Valkey cannot say)."""
    try:
        redis = await get_redis()
        return bool(await redis.exists(f"{FINAL_CLAIM_PREFIX}{job_id}"))
    except REDIS_ERRORS:
        return False


def _send(task_name: str, message: dict[str, Any]) -> None:
    from specivo.tasks import celery_app

    # No publish retry: a broker that is down is a 503, and the service delivers again.
    celery_app.send_task(task_name, args=[message], retry=False)


async def hand_off(event: HandOff) -> Outcome:
    """Queue *event*'s task, or say why not (see the module docstring); :class:`HandOffError` to retry."""
    if event.event_type not in _handlers:
        logger.info("Speech event of unknown type %r dropped (id %s)", event.event_type[:64], event.event_id)
        return Outcome.UNKNOWN_EVENT
    task_name = _handlers[event.event_type]
    if task_name is None:
        logger.debug("Speech event %s (%s) has no handler; dropped", event.event_id, event.event_type)
        return Outcome.NO_HANDLER
    job_id = event.final_job_id()
    if job_id is not None and not await _claim_final(job_id):
        logger.info("Speech event %s: the end of job %s was handed off already", event.event_id, job_id)
        return Outcome.DUPLICATE
    try:
        # Publishing blocks on the broker: off the event loop, so one slow broker stalls no other request.
        await asyncio.to_thread(_send, task_name, event.message())
    except Exception as exc:  # noqa: BLE001 - any broker failure means "not queued": give the claim back, retry
        if job_id is not None:
            await _release_final(job_id)
        raise HandOffError(f"cannot queue {task_name} ({describe_error(exc)})") from None
    return Outcome.QUEUED
