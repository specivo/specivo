"""Importing a chat's older history: the job, and who it works as.

What is stored, and what stays out, is the conversations package's
(``conversations.api.history_import``). Here:

- :func:`start`: a small file is stored at once; a larger one is kept, and the
  job is queued once the import is committed;
- :func:`run`, the job: one import after the other, a batch of messages in
  each transaction. A run that is stopped leaves whole batches behind, and the
  next one goes on where it stopped.

The job is the person or agent who asked for the import, through the same key
(:func:`_acting`). Before every batch it is checked again that they may do it:
a deactivated account, a revoked or narrowed key, a lost permission, another
person behind the agent, or a chat that was paused ends the import. So does
trying :data:`MAX_ATTEMPTS` times for nothing, or a day going by. However it
ends, the file is deleted with it. Errors are noted and logged as codes and
class names, since their text can quote a message.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.exceptions import AppError
from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services import acting_principal, api_key_scope
from specivo.services.api_key_service import check_key_usable

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Failed tries in a row before the job gives up.
MAX_ATTEMPTS = 5

_imports = conversations.history_import
_rows = conversations.history_import_rows
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="history-import-dispatch")


async def start(
    session: AsyncSession, chat: conversations.Conversation, file: conversations.history_import.HistoryFile, actor: User
) -> conversations.HistoryImport:
    """Import *file* into *chat*, now or by the job: the state says which."""
    row = await _imports.start(session, chat, file, actor)
    if row.finished_at is None:
        _pending.append(session, row.id)
    return row


async def run(session: AsyncSession, should_stop: Callable[[], bool] = lambda: False) -> int:
    """Go on with the open imports until they ended or *should_stop*; how many ended.

    An import that starts meanwhile is done too: its own task found this one
    at work and left. One that failed waits for the next run.
    """
    ended = 0
    tried: set[int] = set()
    while not should_stop():
        waiting = [import_id for import_id in await _rows.open_ids(session) if import_id not in tried]
        await session.commit()
        if not waiting:
            break
        import_id = waiting[0]
        tried.add(import_id)
        try:
            await _carry_on(session, import_id, should_stop)
        except AppError as exc:  # not allowed any more, or not now: nobody waits for that to change
            await session.rollback()
            await _give_up(session, import_id, exc.code)
        except Exception as exc:  # noqa: BLE001 - one import must not keep the others from running
            await session.rollback()
            error = type(getattr(exc, "orig", None) or exc).__name__
            logger.warning("Chat history import %d could not go on: %s", import_id, error)
            await _note_failure(session, import_id, error)
        await session.commit()
        row = await _rows.get(session, import_id)
        ended += row is None or row.finished_at is not None
        await session.commit()
    return ended


async def _carry_on(session: AsyncSession, import_id: int, should_stop: Callable[[], bool]) -> None:
    row = await _begin(session, import_id)
    if row is None:
        return
    feed = await _imports.feed(session, row)
    await session.commit()
    if feed is None:
        raise AppError(code="file_missing", message="The file of the import is gone")
    more = True
    while more and not should_stop():
        messages = await feed.next()
        async with _acting(session, import_id) as actor:
            more = await _imports.take(session, import_id, messages, actor)
            await session.commit()


async def _begin(session: AsyncSession, import_id: int) -> conversations.HistoryImport | None:
    """Count the try before it is made: a worker that is killed in the middle cannot count it afterwards."""
    row = await _rows.locked(session, import_id)
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        raise AppError(code="interrupted", message="The import was interrupted too often")
    row.attempts += 1
    await session.commit()
    return row


@asynccontextmanager
async def _acting(session: AsyncSession, import_id: int) -> AsyncIterator[User]:
    """Whoever asked for the import, through what they asked, as they are now; :class:`AppError` if they may not act."""
    row = await _rows.get(session, import_id)
    if row is None:
        raise AppError(code="import_missing", message="The import is gone")
    if row.created_at + _imports.MAX_AGE < datetime.now(UTC):
        raise AppError(code="expired", message="The import took too long")
    actor = await session.get(User, row.user_id, populate_existing=True) if row.user_id is not None else None
    if actor is None:
        raise AppError(code="account_missing", message="The account is gone")
    if not row.through_key:
        # The session is not kept with the import, and signing out does not end it. A changed password does: it
        # is how an account is taken back.
        changed = actor.password_changed_at
        if actor.must_change_password or (changed is not None and changed > row.created_at):
            raise AppError(code="password_changed", message="The password was changed")
        # Not as in the browser: nothing here needs a person at one.
        with (
            api_key_scope.bound_scope(),
            acting_principal.bound(None),
            acting_principal.signed_in(actor.id, by_token=True),
        ):
            yield actor
        return
    key = await session.get(ApiKey, row.api_key_id, populate_existing=True) if row.api_key_id is not None else None
    if key is None or key.user_id != actor.id:
        raise AppError(code="api_key_invalid", message="The API key is gone")
    await check_key_usable(session, key, actor, None, check_ip=False)  # the address was checked with the upload
    principal = acting_principal.resolve(actor, key, row.agent_session_id)
    if (principal.on_behalf_of_id, principal.autonomous) != (row.on_behalf_of_id, row.autonomous):
        raise AppError(code="on_behalf_of_changed", message="The agent works for somebody else now")
    with acting_principal.bound(principal), api_key_scope.bound_scope():
        await api_key_scope.activate_api_key_scope(session, key)
        await acting_principal.require_active_person(session, actor, principal)
        yield actor


async def _give_up(session: AsyncSession, import_id: int, error: str) -> None:
    row = await _rows.locked(session, import_id)
    if row is not None:
        logger.info("Chat history import %d ended: %s", import_id, error)
        await _rows.end(session, row, error)


async def _note_failure(session: AsyncSession, import_id: int, error: str) -> None:
    row = await _rows.locked(session, import_id)
    if row is None:
        return
    row.error = error[:100]
    if row.attempts >= MAX_ATTEMPTS:
        await _rows.end(session, row, error)


def _dispatch() -> None:
    from specivo.tasks.conversations import run_chat_history_imports

    try:
        run_chat_history_imports.apply_async(retry=False)
    except Exception as exc:  # noqa: BLE001 - the periodic run takes it up within minutes
        logger.warning("Could not queue the chat history import: %s", type(exc).__name__)


def _queue_committed(_import_ids: list[int]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(_dispatch)


_pending: AfterCommitQueue[int] = AfterCommitQueue("chat_history_imports", _queue_committed)
