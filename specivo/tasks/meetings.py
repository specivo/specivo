"""Meeting tasks.

- expire_meeting_media: daily, delete the recordings of meetings held longer
  ago than their project's ``meeting_media_retention_days`` (transcripts stay;
  ``MeetingMediaService.expire``).
- sweep_stale_media_parts: hourly, remove upload files a killed process left
  behind (``.media-*.part`` untouched for longer than any upload may run,
  ``meeting_media_pace.stale_part_age``), so they stop counting against free
  space within hours.
- probe_meeting_media: after an upload or replace, hand the recording to the
  isolated media worker (``specivo.tasks.media.probe_media_file``), and
  queue collect_meeting_media_probe, which picks up the result the media
  worker left in Valkey and stores it (``meeting_media_probe``). The media
  worker itself can queue nothing here.
- link_passages: after a transcript import or a review change (queued once
  the transaction commits, ``passage_link_hooks``), make the meeting's
  issue-key rule links match its passage texts
  (``passage_link_rules.link_conversation``), autonomously; keys of other
  projects on the rights of whoever made the change.
- sweep_media_probes: hourly, give up probes past their attempts and queue
  again those lost or failed for a reason that may pass (and recordings
  stored before the metadata existed).
"""

from __future__ import annotations

import logging

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import celery_app
from specivo.tasks._async import run_async

logger = logging.getLogger(__name__)

_EXPIRE_LOCK_KEY = "specivo:expire_meeting_media"
_EXPIRE_LOCK_TIMEOUT = 600  # seconds


@celery_app.task(bind=True, max_retries=1, default_retry_delay=60)
def expire_meeting_media(self) -> None:
    """Delete meeting recordings past their project's retention; the transcripts stay."""
    try:
        run_async(_expire_meeting_media_async())
    except Exception as exc:
        logger.warning("Meeting media retention failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _expire_meeting_media_async() -> int:
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.tasks._async import task_session

    async with beat_lock(_EXPIRE_LOCK_KEY, _EXPIRE_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Meeting media retention skipped: another worker holds the lock")
            return 0
        now = utcnow()
        async with task_session() as session:
            count = await MeetingMediaService().expire(session, now)
            await session.commit()
        if count:
            logger.info("Meeting media retention: deleted %d recordings", count)
        return count


@celery_app.task(ignore_result=True, soft_time_limit=120, time_limit=150)
def sweep_stale_media_parts() -> int:
    """Remove ``.media-*.part`` files untouched for longer than any upload may run; how many.

    Such a file belongs to no upload any more (a killed process): the age
    (``meeting_media_pace.stale_part_age``) exceeds the deadline of the largest
    upload any configuration accepts.
    """
    from specivo.core.utils import utcnow
    from specivo.services.attachment_service import AttachmentService
    from specivo.services.meeting_media_pace import stale_part_age
    from specivo.services.meeting_media_store import sweep_stale_parts

    stale = sweep_stale_parts(AttachmentService.upload_dir(), utcnow() - stale_part_age())
    if stale:
        logger.info("Meeting media: removed %d unfinished uploads left behind", stale)
    return stale


# ---------------------------------------------------------------------------
# Technical metadata (ffprobe)
# ---------------------------------------------------------------------------

#: How often beat runs the sweep; mirrored as a literal in ``specivo/tasks/__init__.py``.
PROBE_SWEEP_INTERVAL_SECONDS = 3600
#: How often the collecting task looks for a result: after 5 s, doubling up to a minute, for about 40 minutes.
COLLECT_FIRST_DELAY = 5
COLLECT_MAX_DELAY = 60
COLLECT_MAX_TRIES = 45


def _media_worker_ready() -> bool:
    from specivo.services.media_tools_status import media_worker_ready
    from specivo.tasks import MEDIA_QUEUE

    return media_worker_ready(str(celery_app.conf.broker_url), MEDIA_QUEUE)


@celery_app.task(ignore_result=True, soft_time_limit=60, time_limit=90)
def probe_meeting_media(meeting_id: int, attachment_id: int) -> bool:
    """Hand the recording to the isolated media worker and schedule the collection of its result.

    Does nothing while no media worker has reported (the recording stays
    ``pending`` for the sweep) or when the meeting no longer holds
    *attachment_id*. Returns whether a probe was queued.
    """
    import uuid

    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_probe import PROBE_EXPIRES_SECONDS, claim
    from specivo.tasks._async import task_session
    from specivo.tasks.media import probe_media_file

    if not _media_worker_ready():
        logger.info("Meeting media: no media worker has reported; the probe of meeting %d waits", meeting_id)
        return False

    async def _claim() -> str | None:
        async with task_session() as session:
            name = await claim(session, meeting_id, attachment_id, utcnow())
            await session.commit()
            return name

    disk_filename = run_async(_claim())
    if disk_filename is None:
        return False
    task_id = str(uuid.uuid4())
    probe_media_file.apply_async(args=[disk_filename], task_id=task_id, expires=PROBE_EXPIRES_SECONDS)
    collect_meeting_media_probe.apply_async(args=[task_id, meeting_id, attachment_id], countdown=COLLECT_FIRST_DELAY)
    return True


#: The largest result read back from the media worker; a real one is a few KiB.
MAX_RESULT_BYTES = 64 * 1024
_INVALID = {"status": "failed", "error": "invalid_result"}


def take_result(task_id: str) -> dict | None:
    """The media worker's result for *task_id* (JSON), removed from Valkey; None while there is none.

    The worker is not trusted: of a value over :data:`MAX_RESULT_BYTES` no more
    than that is read before it is deleted, and anything that is not a small
    JSON object counts as ``invalid_result`` (the caller validates the rest
    against the schema).
    """
    import json

    import redis

    from specivo.core.media_tools import RESULT_KEY

    key = RESULT_KEY.format(task_id=task_id)
    client = redis.Redis.from_url(str(celery_app.conf.broker_url))
    try:
        # One transaction: its type, at most MAX_RESULT_BYTES + 1 bytes of it, and gone. A larger
        # value is never transferred whole, and nothing can swap it in between.
        pipe = client.pipeline(transaction=True)
        pipe.type(key)
        pipe.getrange(key, 0, MAX_RESULT_BYTES)
        pipe.delete(key)
        kind, raw, _deleted = pipe.execute(raise_on_error=False)
    finally:
        client.close()
    if kind in (b"none", "none"):
        return None
    if kind not in (b"string", "string") or not isinstance(raw, bytes) or len(raw) > MAX_RESULT_BYTES:
        logger.warning("Meeting media: a probe result that is too large or not a string was refused unread")
        return dict(_INVALID)
    try:
        value = json.loads(raw)
    except ValueError, RecursionError:
        return dict(_INVALID)
    return value if isinstance(value, dict) else dict(_INVALID)


@celery_app.task(bind=True, ignore_result=True, max_retries=COLLECT_MAX_TRIES, soft_time_limit=60, time_limit=90)
def collect_meeting_media_probe(self, task_id: str, meeting_id: int, attachment_id: int) -> bool:
    """Store the media worker's result for *task_id* once it is there; look again later while it is not.

    Gives up quietly after :data:`COLLECT_MAX_TRIES` looks: the recording
    stays ``pending``, and the sweep queues the probe again.
    """
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_probe import apply_result
    from specivo.tasks._async import task_session

    result = take_result(task_id)
    if result is None:
        if self.request.retries >= COLLECT_MAX_TRIES:
            logger.info("Meeting media: no probe result for meeting %d; the sweep will try again", meeting_id)
            return False
        raise self.retry(countdown=min(COLLECT_FIRST_DELAY * 2**self.request.retries, COLLECT_MAX_DELAY))

    async def _store() -> bool:
        async with task_session() as session:
            stored = await apply_result(session, meeting_id, attachment_id, result, utcnow())
            await session.commit()
            return stored is not None

    return bool(run_async(_store()))


@celery_app.task(ignore_result=True, soft_time_limit=120, time_limit=150)
def sweep_media_probes() -> int:
    """Give up probes past their attempts, and queue again the ones due (``meeting_media_probe``); how many."""
    from specivo.core.utils import utcnow
    from specivo.services.meeting_media_probe import SWEEP_BATCH, due_for_probe, give_up, queue_probes
    from specivo.tasks._async import task_session

    async def _due() -> list[tuple[int, int]]:
        now = utcnow()
        async with task_session() as session:
            given_up = await give_up(session, now)
            due = await due_for_probe(session, now, SWEEP_BATCH)
            await session.commit()
        if given_up:
            logger.warning("Meeting media: gave up the probe of %d recordings", given_up)
        return due

    due = run_async(_due())
    if not due or not _media_worker_ready():
        return 0
    queued = queue_probes(due)
    if queued:
        logger.info("Meeting media: queued %d probes again", queued)
    return queued


# ---------------------------------------------------------------------------
# Passage links: the issue-key rule
# ---------------------------------------------------------------------------


@celery_app.task(
    bind=True, ignore_result=True, max_retries=2, default_retry_delay=30, soft_time_limit=120, time_limit=150
)
def link_passages(
    self,
    conversation_id: int,
    passage_ids: list[str] | None = None,
    actor: dict[str, int | None] | None = None,
    grants: list[list[object]] | None = None,
) -> None:
    """Link the issue keys said in a conversation's passages (all, or *passage_ids*); retried on database errors.

    *actor* is who made the change (``passage_link_actor.RuleActor``); keys of
    other projects link only on their rights, and only the keys of *grants*
    (the keys they wrote, ``passage_link_hooks.grants_json``). Without them (a
    job queued before they were carried) the run links keys of the own project only.
    """
    from sqlalchemy.exc import DBAPIError

    try:
        run_async(_link_passages_async(conversation_id, passage_ids, actor, grants))
    except DBAPIError as exc:
        logger.warning("Passage links of conversation %d failed: %s", conversation_id, type(exc).__name__)
        raise self.retry(exc=exc)  # noqa: B904


async def _link_passages_async(
    conversation_id: int,
    passage_ids: list[str] | None = None,
    actor: dict[str, int | None] | None = None,
    grants: list[list[object]] | None = None,
) -> tuple[int, int] | None:
    import uuid

    from specivo.services import acting_principal
    from specivo.services.passage_link_actor import RuleActor
    from specivo.services.passage_link_hooks import grants_from_json
    from specivo.services.passage_link_rules import link_conversation
    from specivo.tasks._async import task_session

    ids = [uuid.UUID(pid) for pid in passage_ids] if passage_ids is not None else None
    with acting_principal.autonomous():
        async with task_session() as session:
            result = await link_conversation(
                session, conversation_id, ids, RuleActor.from_json(actor), grants_from_json(grants)
            )
            await session.commit()
    if result is not None and any(result):
        logger.info("Passage links of conversation %d: %d added, %d removed", conversation_id, *result)
    return result
