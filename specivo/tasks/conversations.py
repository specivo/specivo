"""Conversation tasks.

- sweep_conversation_orphans: nightly, run the conversations orphan sweep
  (``conversations.api.sweep_orphans``) and write what it found as audit
  events: ``conversation_orphan_found`` for a conversation whose project or
  owner is gone and for a member row of a deleted user (reported only),
  ``conversation_access_repaired`` for a meeting conversation whose access or
  members had drifted from the meeting's (repaired in the same transaction),
  and ``conversation_orphan_found`` for a passage link whose passage is gone
  or in another conversation (reported only).
  Details hold ids and the finding, never text.
- ensure_conversation_partitions: daily, and once when a worker starts:
  for each conversation kind in use, its month partitions from the current
  month to three ahead, and the months waiting in its default partition
  (``specivo.services.conversation_partitions``). Audited as
  ``conversation_partitions_created`` when it created any.
- apply_conversation_retention: daily, after both: delete the text of
  conversations past their retention (``specivo.services.conversation_retention``),
  audited as ``conversation_retention_applied``. What a run could not do,
  the next one does.
- index_conversations: when a worker starts, and daily: index the
  conversations the search index does not have yet, or that older rules cut
  (``specivo.services.conversation_index_backfill``), then queue the
  embedding of what has none.
- sweep_request_gaps: every five minutes, tell people of the client requests
  that wait too long (``specivo.services.chat_request_reminders``).
- run_conversation_erasures: when an administrator confirms the erasure of a
  person, and every ten minutes: carry out the confirmed requests
  (``specivo.services.conversation_erasure``). A run that was stopped is
  taken up by the next one.
- run_chat_history_imports: when somebody imports a larger export file into a
  chat, and every ten minutes: store its messages, batch by batch
  (``specivo.services.chat_history_import``). Taken up alike.
- suggest_requests: ask the project's own AI provider about the latest messages
  of a chat (``specivo.services.request_suggestion_run``), because somebody
  asked or after new messages. Never retried: the next one reads the same.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from celery.signals import worker_ready

from specivo.core.error_text import describe_error
from specivo.core.locks import beat_lock
from specivo.tasks import MEDIA_WORKER, celery_app
from specivo.tasks._async import run_async

if TYPE_CHECKING:
    from specivo.core.lock_namespaces import LockNamespace

logger = logging.getLogger(__name__)

_SWEEP_LOCK_KEY = "specivo:sweep_conversation_orphans"
_SWEEP_LOCK_TIMEOUT = 1800  # seconds
_INDEX_LOCK_KEY = "specivo:index_conversations"
_INDEX_LOCK_TIMEOUT = 3600  # seconds
_RETENTION_LOCK_KEY = "specivo:apply_conversation_retention"
_RETENTION_LOCK_TIMEOUT = 7200  # seconds
_GAPS_LOCK_KEY = "specivo:sweep_request_gaps"
_GAPS_LOCK_TIMEOUT = 600  # seconds
_SUGGEST_LOCK_TIMEOUT = 600  # seconds; one call of the model, and what goes before and after it


@celery_app.task(bind=True, max_retries=1, default_retry_delay=300)
def sweep_conversation_orphans(self) -> None:
    """Report conversation orphans and repair drifted meeting access; see the module docstring."""
    try:
        run_async(_sweep_async())
    except Exception as exc:
        logger.warning("Conversation orphan sweep failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _sweep_async() -> int:
    from specivo.services import acting_principal
    from specivo.services.conversation_orphans import sweep_and_audit
    from specivo.tasks._async import task_session

    async with beat_lock(_SWEEP_LOCK_KEY, _SWEEP_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Conversation orphan sweep skipped: another worker holds the lock")
            return 0
        with acting_principal.autonomous():
            async with task_session() as session:
                found = await sweep_and_audit(session, commit=True)
                await session.commit()
    if found:
        logger.info("Conversation orphan sweep: %d findings", found)
    return found


@celery_app.task(bind=True, max_retries=1, default_retry_delay=300)
def ensure_conversation_partitions(self) -> None:
    """Create the month partitions of the conversation kinds in use; see the module docstring."""
    try:
        run_async(_ensure_partitions_async())
    except Exception as exc:
        logger.warning("Conversation partition maintenance failed: %s", describe_error(exc))
        raise self.retry(exc=exc) from exc


async def _ensure_partitions_async() -> dict[str, list[str]]:
    from specivo.services import acting_principal
    from specivo.services.conversation_partitions import ensure_and_audit
    from specivo.tasks._async import task_session

    with acting_principal.autonomous():
        async with task_session() as session:
            created = await ensure_and_audit(session, commit=True)
            await session.commit()
    return created


@celery_app.task(max_retries=0)
def apply_conversation_retention() -> None:
    """Delete the conversations' text past its retention; see the module docstring."""
    try:
        run_async(_apply_retention_async())
    except Exception as exc:  # noqa: BLE001 - what is left goes with the next daily run
        logger.warning("Conversation retention stopped: %s", describe_error(exc))


async def _apply_retention_async() -> None:
    from specivo.services import acting_principal
    from specivo.services.conversation_retention import run_and_audit
    from specivo.tasks._async import task_session

    async with beat_lock(_RETENTION_LOCK_KEY, _RETENTION_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Conversation retention skipped: another worker holds the lock")
            return
        with acting_principal.autonomous():
            async with task_session() as session:
                result = await run_and_audit(session)
    if result.did_anything:
        logger.info(
            "Conversation retention: %d months dropped, messages deleted from %d conversations, %d failures",
            len(result.dropped),
            len(result.messages),
            len(result.failures),
        )


@celery_app.task(bind=True, ignore_result=True, max_retries=1, default_retry_delay=300)
def index_conversations(self) -> None:
    """Index the conversations that wait for it; see the module docstring."""
    from specivo.tasks.embeddings import embed_missing_conversation_chunks

    failure = None
    try:
        run_async(_index_async())
    except Exception as exc:  # noqa: BLE001 - logged without its content, then retried
        failure = describe_error(exc)
        logger.warning("Indexing conversations for search failed: %s", failure)
    embed_missing_conversation_chunks.apply_async(retry=False)
    if failure is not None:  # outside the except block: the error itself, which can quote the text, is not chained
        raise self.retry(exc=RuntimeError(failure))


async def _index_async() -> int:
    from specivo.services import conversation_index_backfill
    from specivo.tasks._async import task_session

    async with beat_lock(_INDEX_LOCK_KEY, _INDEX_LOCK_TIMEOUT) as acquired:
        if not acquired:
            return 0
        async with task_session() as session:
            return await conversation_index_backfill.run(session)


@worker_ready.connect
def _index_at_start(**_kwargs) -> None:
    """Queue the index backfill once when a worker starts: after an upgrade nobody has to run anything."""
    if MEDIA_WORKER:
        return
    try:
        index_conversations.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - a start-up step must not stop the worker
        logger.warning("Could not queue the conversation index backfill: %s", describe_error(exc))


@celery_app.task(max_retries=0)
def sweep_request_gaps() -> None:
    """Remind of the client requests that wait too long; what fails is tried again by the next run."""
    try:
        run_async(_sweep_gaps_async())
    except Exception as exc:  # noqa: BLE001 - the next run is five minutes away
        logger.warning("Request reminder sweep failed: %s", describe_error(exc))


async def _sweep_gaps_async() -> int:
    from specivo.services import acting_principal
    from specivo.services.chat_request_reminders import sweep
    from specivo.tasks._async import task_session

    async with beat_lock(_GAPS_LOCK_KEY, _GAPS_LOCK_TIMEOUT) as acquired:
        if not acquired:
            logger.debug("Request reminder sweep skipped: another worker holds the lock")
            return 0
        with acting_principal.autonomous():
            async with task_session() as session:
                reminded = await sweep(session)
    if reminded:
        logger.info("Request reminder sweep: %d requests", reminded)
    return reminded


@celery_app.task(max_retries=0)
def run_conversation_erasures() -> None:
    """Carry out the confirmed erasures; what fails is noted on the request and tried again by the next run."""
    try:
        run_async(_run_erasures_async())
    except Exception as exc:  # noqa: BLE001 - an error's text can quote what is being erased
        logger.warning("Conversation erasure stopped: %s", type(exc).__name__)


async def _run_erasures_async() -> int:
    from specivo.core.lock_namespaces import LockNamespace
    from specivo.core.task_limits import soft_limit_reached
    from specivo.services import acting_principal
    from specivo.services.conversation_erasure import run
    from specivo.tasks._async import task_session

    async with _only_worker(LockNamespace.CONVERSATION_ERASURE) as acquired:
        if not acquired:
            logger.debug("Conversation erasure skipped: another worker is at it")
            return 0
        with acting_principal.autonomous():
            async with task_session() as session:
                ended = await run(session, soft_limit_reached)
    if ended:
        logger.info("Conversation erasure: %d requests ended", ended)
    return ended


@asynccontextmanager
async def _only_worker(namespace: LockNamespace) -> AsyncIterator[bool]:
    """Whether this worker is the one at the job of *namespace*.

    A lock of the database: it goes with a killed worker, so the next run takes the job up at once.
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings
    from specivo.core.locks import try_advisory_lock

    engine = create_async_engine(get_settings().database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with try_advisory_lock(engine, namespace, 0) as acquired:
            yield acquired
    finally:
        await engine.dispose()


@celery_app.task(max_retries=0)
def run_chat_history_imports() -> None:
    """Go on with the imports of older history; what fails is noted on the import and tried again by the next run."""
    try:
        run_async(_run_history_imports_async())
    except Exception as exc:  # noqa: BLE001 - an error's text can quote what is being imported
        logger.warning("Chat history import stopped: %s", type(exc).__name__)


async def _run_history_imports_async() -> int:
    from specivo.core.lock_namespaces import LockNamespace
    from specivo.core.task_limits import soft_limit_reached
    from specivo.services.chat_history_import import run
    from specivo.tasks._async import task_session

    async with _only_worker(LockNamespace.CHAT_HISTORY_IMPORT) as acquired:
        if not acquired:
            logger.debug("Chat history import skipped: another worker is at it")
            return 0
        async with task_session() as session:
            ended = await run(session, soft_limit_reached)
    if ended:
        logger.info("Chat history import: %d imports ended", ended)
    return ended


@worker_ready.connect
def _ensure_partitions_at_start(**_kwargs) -> None:
    """Run the partition check once when a worker starts (the beat entry first fires a day later).

    Not in the isolated media worker, which has no database.
    """
    if MEDIA_WORKER:
        return
    try:
        run_async(_ensure_partitions_async())
        logger.info("Conversation partitions checked at worker start")
    except Exception as exc:  # noqa: BLE001 - a start-up check must not stop the worker
        logger.warning("Conversation partition check at worker start failed: %s", describe_error(exc))


@celery_app.task
def suggest_requests(conversation_id: int, user_id: int | None = None) -> dict[str, object]:
    """Suggestions about requests of one chat, for *user_id* or after new messages; see the module docstring."""
    result: dict[str, object] = run_async(_suggest_async(conversation_id, user_id))
    return result


async def _suggest_async(conversation_id: int, user_id: int | None) -> dict[str, object]:
    from specivo.core import cooldown
    from specivo.core.constants import REQUEST_SUGGESTION_AUTO_SECONDS
    from specivo.services.request_suggestion_run import suggest
    from specivo.tasks._async import task_session

    key = f"specivo:conversation_suggestions:{conversation_id}"
    async with beat_lock(key, _SUGGEST_LOCK_TIMEOUT) as acquired:
        if not acquired:
            return {"status": "busy"}
        if user_id is None and await cooldown.claim(f"{key}:auto", REQUEST_SUGGESTION_AUTO_SECONDS) is not None:
            return {"status": "paused"}
        async with task_session() as session:
            result = await suggest(session, conversation_id, user_id)
            return result.as_dict()
