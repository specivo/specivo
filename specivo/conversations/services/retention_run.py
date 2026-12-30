"""The daily run that deletes the conversations' text past their retention.

:func:`apply` carries out a plan (:mod:`~specivo.conversations.services.retention`),
each step in its own transaction, so a run that stops part way leaves whole
steps behind and the next one goes on from there:

1. **Floors** move forward first (``conversations.retention_floor``): from
   then on nothing older is stored.
2. **Whole months** are dropped, every sibling partition together
   (``partitions.drop_month``), under the lock that keeps every writer out. A
   month with rows of a held conversation stays, and so does one that rows of
   another month point into.
3. **One conversation at a time**, in batches of :data:`BATCH` messages: the
   others of a held month, and those kept for fewer days. The conversation's
   row is locked as every writer locks it; one that is busy is left for the
   next run (``SKIP LOCKED``), and its hold and its days are read again under
   the lock.
4. **What is left of them**: the keys of external message ids, requests that
   ended before the floor (with what people were told about them) and the
   batches that brought them. Last, the accounts of deleted chats that no other
   chat names (``erasure.forget_unseen_accounts``).

In the transaction that deletes passages, the excerpts of them go or shrink
(which tells core, so its links go too), and core clears what it keeps of a
transcript (:func:`register_expired`). Their embeddings go with their chunks.

A step that fails (a lock not granted within a second, usually) is noted by
its error's class; a month is tried again a few times (:data:`RETRY_AFTER`),
the rest by the next run.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import batched
from typing import Any, cast

from sqlalchemy import CursorResult, case, delete, exists, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.ids import id_lower_bound, month_bounds
from specivo.conversations.models.conversation import Conversation, MessageKey
from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision, PassageRevisionOriginal
from specivo.conversations.models.request import Request
from specivo.conversations.models.request_suggestion import RequestSuggestion
from specivo.conversations.models.source import IngestBatch
from specivo.conversations.services import erasure, excerpt_hooks, index, partitions, retention
from specivo.conversations.services.conversation_service import announce_write
from specivo.conversations.services.retention import ConversationPlan, IdRange, MonthPlan, Plan
from specivo.core.sql_ids import id_in

logger = logging.getLogger(__name__)

#: Messages of a conversation deleted in one transaction.
BATCH = 5000
#: Conversations looked after in one transaction in the steps that touch a few rows of each.
CONVERSATIONS = 200
#: The error noted for a conversation somebody else was writing to.
BUSY = "busy"
#: An account no chat names any more is kept this long: a batch may be bringing its first message.
UNSEEN_FOR = timedelta(days=1)
#: Seconds before a month that failed is tried again: a backup, say, holds every table for as long as it reads.
RETRY_AFTER = (60, 300, 900, 1800)

_UNSYNCED: dict[str, Any] = {"synchronize_session": False}

#: Lock core's rows of the conversations, before any lock here (a writer in core takes them in that order).
LockOwners = Callable[[AsyncSession, Collection[int]], Awaitable[None]]
#: Passages before an id went: ``(session, conversation ids, those of them without any passage left, upper id)``.
Forget = Callable[[AsyncSession, Collection[int], Collection[int], uuid.UUID], Awaitable[None]]
_expired_hooks: dict[str, tuple[LockOwners, Forget]] = {}


def register_expired(kind: str, lock: LockOwners, forget: Forget) -> None:
    """Call *forget* after passages of *kind* expired, in their transaction, which *lock* began.

    Core clears what it made of a transcript.
    """
    _expired_hooks[kind] = (lock, forget)


@dataclass(frozen=True, slots=True)
class Failure:
    """What a run could not do; ``error`` is a class name or :data:`BUSY`, never a message."""

    #: ``chat 2024-06``, ``conversation 12``, or a step's name.
    target: str
    error: str


@dataclass(slots=True)
class Result:
    """What a run did."""

    dropped: list[MonthPlan] = field(default_factory=list)
    partitions: int = 0
    #: Months with a held conversation, and months that rows of another month point into.
    held: list[MonthPlan] = field(default_factory=list)
    blocked: list[MonthPlan] = field(default_factory=list)
    #: Messages deleted one by one, by conversation.
    messages: dict[int, int] = field(default_factory=dict)
    requests: int = 0
    message_keys: int = 0
    ingest_batches: int = 0
    failures: list[Failure] = field(default_factory=list)
    #: The run ended before it was through.
    stopped: bool = False

    @property
    def did_anything(self) -> bool:
        removed = self.dropped or self.messages or self.requests or self.message_keys or self.ingest_batches
        return bool(removed or self.blocked or self.failures or self.stopped)


async def apply(
    session: AsyncSession, at: datetime, result: Result, should_stop: Callable[[], bool] = lambda: False
) -> None:
    """Delete what is past its retention at *at*; *result* is filled as it goes, also when the run is stopped.

    *should_stop* is asked before every step: the rest is left for the next run.
    """
    ports.ensure_core()
    plan = await retention.make_plan(session, at)
    await session.commit()
    run = _Run(session, plan, result, should_stop)
    await run.move_floors()
    for month in plan.months:
        await run.month(month)
    for conversation in plan.conversations.values():
        await run.conversation(conversation)
    await run.failed_months()
    await run.leftovers()


def _name(month: MonthPlan) -> str:
    return f"{month.kind} {month.month:%Y-%m}"


class _Run:
    def __init__(self, session: AsyncSession, plan: Plan, result: Result, should_stop: Callable[[], bool]) -> None:
        self.should_stop = should_stop
        self.session = session
        self.plan = plan
        self.result = result
        self.failed: list[MonthPlan] = []

    async def _step[**P, T](
        self, target: str, work: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T | None:
        """*work* in a transaction of its own; what fails is noted and leaves nothing behind."""
        if self.should_stop():
            self.result.stopped = True
            return None
        try:
            await self.session.execute(
                text("SELECT set_config('lock_timeout', :value, true)"), {"value": partitions.LOCK_TIMEOUT}
            )
            done = await work(*args, **kwargs)
            await self.session.commit()
        except Exception as exc:  # noqa: BLE001 - one step must not keep the others from running
            await self.session.rollback()
            error = type(getattr(exc, "orig", None) or exc).__name__
            self.result.failures.append(Failure(target, error))
            logger.warning("Conversation retention could not finish %s: %s", target, error)
            return None
        return done

    # ------------------------------------------------------------------
    # 1. Floors
    # ------------------------------------------------------------------

    async def move_floors(self) -> None:
        by_floor: dict[datetime, list[int]] = {}
        for cid, floor in self.plan.floors.items():
            by_floor.setdefault(floor, []).append(cid)
        for floor, ids in sorted(by_floor.items()):
            for part in batched(sorted(ids), CONVERSATIONS, strict=False):
                await self._step("floors", self._move, part, floor)

    async def _move(self, ids: Sequence[int], floor: datetime) -> None:
        free = (
            select(Conversation.id)
            .where(
                id_in(Conversation.id, ids),
                Conversation.legal_hold.is_(False),
                or_(Conversation.retention_floor.is_(None), Conversation.retention_floor < floor),
            )
            .order_by(Conversation.id)
            .with_for_update(skip_locked=True)
        )
        starts = Conversation.history_starts_at
        await self.session.execute(
            update(Conversation)
            .where(id_in(Conversation.id, list(await self.session.scalars(free))))
            .values(
                retention_floor=floor,
                history_starts_at=case((starts.is_not(None), func.greatest(starts, floor)), else_=None),
                updated_at=Conversation.updated_at,
            )
            .execution_options(**_UNSYNCED)
        )

    # ------------------------------------------------------------------
    # 2. Whole months
    # ------------------------------------------------------------------

    async def month(self, month: MonthPlan) -> None:
        if month.action == retention.HELD:
            self.result.held.append(month)
        elif month.action == retention.BLOCKED:
            self.result.blocked.append(month)
        else:
            failures = len(self.result.failures)
            dropped = await self._step(_name(month), self._drop, month)
            if len(self.result.failures) > failures:
                self.failed.append(month)
            if dropped is not None:
                self.result.partitions += dropped
                self.result.dropped.append(month)

    async def failed_months(self) -> None:
        """Try the months again that failed, a few times; a failure that is made good is no longer reported."""
        for seconds in RETRY_AFTER:
            if not self.failed or not await self._pause(seconds):
                return
            again, self.failed = self.failed, []
            targets = {_name(month) for month in again}
            self.result.failures = [one for one in self.result.failures if one.target not in targets]
            for month in again:
                await self.month(month)

    async def _pause(self, seconds: int) -> bool:
        """Wait, unless the run is told to stop meanwhile."""
        for _second in range(seconds):
            if self.should_stop():
                return False
            await asyncio.sleep(1)
        return True

    async def _drop(self, month: MonthPlan) -> int | None:
        session = self.session
        await self._lock_owners(month.kind, month.conversation_ids)
        await partitions.hold_writers(session)
        lower, upper = month_bounds(month.month)
        held = await session.scalars(
            select(Conversation.id).where(Conversation.kind == month.kind, Conversation.legal_hold.is_(True))
        )
        if await retention.present(session, month.kind, lower, upper, held.all()):
            self.result.held.append(month)  # a hold set since the plan was made
            return None
        await excerpt_hooks.expire(session, month.conversation_ids, lower, upper)
        # Asked before the drop, which keeps every reader out until the step ends.
        emptied = await self._emptied(month.kind, month.conversation_ids, lower, upper)
        dropped = await partitions.drop_month(session, month.kind, month.month, today=self.plan.at.date())
        await self._forget(month.kind, month.conversation_ids, emptied, upper)
        logger.info("Conversation retention drops %s %s", month.kind, f"{month.month:%Y-%m}")
        return len(dropped)

    async def _lock_owners(self, kind: str, ids: Collection[int]) -> None:
        if ids and kind in _expired_hooks:
            await _expired_hooks[kind][0](self.session, ids)

    async def _forget(self, kind: str, ids: Collection[int], emptied: Collection[int], upper: uuid.UUID) -> None:
        if ids and kind in _expired_hooks:
            await _expired_hooks[kind][1](self.session, ids, emptied, upper)

    async def _emptied(self, kind: str, ids: Collection[int], lower: uuid.UUID | None, upper: uuid.UUID) -> set[int]:
        """The conversations with no passage outside the range; asked only for a kind whose core wants to know."""
        if not ids or kind not in _expired_hooks:
            return set()
        outside = Passage.id >= upper if lower is None else or_(Passage.id < lower, Passage.id >= upper)
        left = exists().where(Passage.kind == kind, Passage.conversation_id == Conversation.id, outside)
        return set(await self.session.scalars(select(Conversation.id).where(id_in(Conversation.id, ids), ~left)))

    # ------------------------------------------------------------------
    # 3. One conversation at a time
    # ------------------------------------------------------------------

    async def conversation(self, conversation: ConversationPlan) -> None:
        for rows in conversation.ranges:
            cid, gone = conversation.conversation_id, BATCH
            while gone == BATCH:
                gone = await self._step(f"conversation {cid}", self._batch, conversation, rows) or 0
                if gone:
                    self.result.messages[cid] = self.result.messages.get(cid, 0) + gone

    async def _batch(self, conversation: ConversationPlan, rows: IdRange) -> int:
        """Delete the oldest messages of *rows*; how many. Fewer than :data:`BATCH`: that was all."""
        session, cid, kind = self.session, conversation.conversation_id, conversation.kind
        await self._lock_owners(kind, [cid])
        floor = await self._free(conversation)
        if floor is None:
            return 0
        upper = min(rows.upper, id_lower_bound(floor))
        where: list[Any] = [Passage.kind == kind, Passage.conversation_id == cid, Passage.id < upper]
        if rows.lower is not None:
            where.append(Passage.id >= rows.lower)
        ids = list(await session.scalars(select(Passage.id).where(*where).order_by(Passage.id).limit(BATCH)))
        if len(ids) == BATCH:
            upper = uuid.UUID(int=ids[-1].int + 1)
        await excerpt_hooks.expire(session, [cid], rows.lower, upper)
        await index.remove(session, index.Messages(cid, frozenset(ids)))
        for model, key in (
            (PassageRevisionOriginal, PassageRevisionOriginal.revision_id),
            (PassageRedaction, PassageRedaction.id),
            (PassageRevision, PassageRevision.id),
            (Passage, Passage.id),
        ):
            gone = delete(model).where(model.kind == kind, model.conversation_id == cid, key < upper)
            if rows.lower is not None:
                gone = gone.where(key >= rows.lower)
            await session.execute(gone.execution_options(**_UNSYNCED))
        if len(ids) < BATCH:
            await self._forget(kind, [cid], await self._emptied(kind, [cid], rows.lower, upper), upper)
        return len(ids)

    async def _free(self, conversation: ConversationPlan) -> datetime | None:
        """Lock the conversation and read again what it keeps; None when nothing of it may go now."""
        await announce_write(self.session)
        locked = await self.session.scalar(
            select(Conversation)
            .where(Conversation.id == conversation.conversation_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if locked is None:
            self.result.failures.append(Failure(f"conversation {conversation.conversation_id}", BUSY))
            return None
        if locked.legal_hold:
            return None
        current = await retention.rules(self.session, {locked.project_id})
        return current.floor(locked.kind, locked.project_id, locked.conversation_retention_days, self.plan.at)

    # ------------------------------------------------------------------
    # 4. What is left
    # ------------------------------------------------------------------

    async def leftovers(self) -> None:
        expired = select(Conversation.id).where(
            Conversation.retention_floor.is_not(None), Conversation.legal_hold.is_(False)
        )
        ids = list(await self.session.scalars(expired.order_by(Conversation.id)))
        await self.session.commit()
        for part in batched(ids, CONVERSATIONS, strict=False):
            requests, keys, batches = await self._step("requests and keys", self._tidy, part) or (0, 0, 0)
            self.result.requests += requests
            self.result.message_keys += keys
            self.result.ingest_batches += batches
        unseen_since = self.plan.at - UNSEEN_FOR
        for source_id in await self._step("sources", erasure.sources, self.session) or ():
            await self._step("accounts", erasure.forget_unseen_accounts, self.session, unseen_since, source_id)

    async def _tidy(self, ids: Sequence[int]) -> tuple[int, int, int]:
        session = self.session
        await announce_write(session)
        locked = await session.execute(
            select(Conversation.id, Conversation.kind, Conversation.retention_floor)
            .where(id_in(Conversation.id, ids), Conversation.legal_hold.is_(False))
            .order_by(Conversation.id)
            .with_for_update(skip_locked=True)
        )
        by_floor: dict[tuple[str, datetime], list[int]] = {}
        for cid, kind, floor in locked.tuples().all():
            if floor is not None:
                by_floor.setdefault((kind, floor), []).append(cid)
        requests = keys = batches = 0
        for (kind, floor), mine in by_floor.items():
            requests += await self._forget_requests(mine, floor)
            keys += await self._forget_keys(mine, kind, id_lower_bound(floor))
            batches += await self._delete(
                delete(IngestBatch).where(id_in(IngestBatch.conversation_id, mine), IngestBatch.received_at < floor)
            )
        return requests, keys, batches

    async def _forget_requests(self, conversation_ids: Sequence[int], floor: datetime) -> int:
        """Requests, and suggestions about messages, that ended before *floor*; how many requests."""
        await self._delete(
            delete(RequestSuggestion).where(
                id_in(RequestSuggestion.conversation_id, conversation_ids), RequestSuggestion.last_at < floor
            )
        )
        over = id_in(Request.conversation_id, conversation_ids), Request.last_at < floor
        found = await self.session.execute(select(Request.conversation_id, Request.id).where(*over))
        by_chat: dict[int, list[int]] = {}
        for cid, request_id in found.tuples().all():
            by_chat.setdefault(cid, []).append(request_id)
        for cid, ids in by_chat.items():
            await ports.journal().requests_over(self.session, cid, ids, ids)
        gone = [request_id for ids in by_chat.values() for request_id in ids]
        if gone:
            await self._delete(delete(Request).where(id_in(Request.id, gone)))
        return len(gone)

    async def _forget_keys(self, conversation_ids: Sequence[int], kind: str, upper: uuid.UUID) -> int:
        """The keys go after their messages: until then a deletion in the chat must still find its message."""
        kept = exists().where(
            Passage.kind == kind, Passage.conversation_id == MessageKey.conversation_id, Passage.id < upper
        )
        return await self._delete(
            delete(MessageKey).where(
                id_in(MessageKey.conversation_id, conversation_ids), MessageKey.passage_id < upper, ~kept
            )
        )

    async def _delete(self, statement: Any) -> int:
        result = await self.session.execute(statement.execution_options(**_UNSYNCED))
        return int(cast("CursorResult[object]", result).rowcount or 0)
