"""How long conversations are kept: the rules, and what a run has to delete.

**The rules.** Every kind has a number of whole UTC months the instance keeps
(``CONVERSATION_RETENTION_<KIND>_MONTHS``), counted like the audit log's: the
current month and that many before it stay; 0 keeps everything. A project and
a single chat may ask for fewer days (:data:`DAYS_KINDS`; a meeting follows
the instance only); the shortest wins, and nothing can ask for more
(:func:`require_shorter`). A conversation with a legal hold loses nothing.

**The floor** (:func:`floor_of`): the time before which a conversation keeps
nothing now. A message older than it is not stored, whatever the last run
got to. ``conversations.retention_floor`` is what the runs moved forward: it
stays when the settings are raised later, so what has expired cannot come
back. A held conversation has only that one.

**The plan** (:func:`make_plan`): the months a run drops whole, the months it
cannot drop, and the conversations it takes messages out of one by one. The
run (:mod:`~specivo.conversations.services.retention_run`) and the
administrator's preview both use it. What a row's age is, its id says: the
month it is stored in, for a passage as for its history, attachments,
reactions and chunks.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, func, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import access, ports
from specivo.conversations.ids import add_months, id_lower_bound, month_bounds, month_start
from specivo.conversations.models.conversation import KIND_CHAT, KIND_EMAIL, KIND_MEETING, Conversation
from specivo.conversations.models.passage import Passage, PassageRedaction, PassageRevision
from specivo.conversations.models.request import Request
from specivo.conversations.policy import policy_for
from specivo.conversations.services import partitions
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in

if TYPE_CHECKING:
    from specivo.models.user import User

#: The kinds a project or a chat may keep for fewer days.
DAYS_KINDS = (KIND_CHAT, KIND_EMAIL)
CODE_ON_HOLD = "conversation_on_hold"
#: Says nothing of a hold, as its message.
CODE_KEPT = "conflict"
#: Who has it may set and clear a legal hold, and is told of one.
HOLD_PERMISSION = "manage_project"
CODE_TOO_OLD = "too_old_for_retention"
#: The most held conversations a refusal names.
HELD_SHOWN = 20

#: Ids hold no time before it, so a cutoff before it cuts nothing off.
_FIRST = date(1970, 1, 1)

#: What happens to a month past the retention of its kind.
DROP = "drop"
HELD = "held"
BLOCKED = "blocked"


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Rules:
    """The settings in effect: ``months`` by kind (0: keep), ``days`` by project for those that ask for fewer."""

    months: Mapping[str, int]
    days: Mapping[int, int] = field(default_factory=dict)

    def first_month(self, kind: str, at: datetime) -> date | None:
        """The oldest month of *kind* the instance keeps at *at*; None when it keeps everything."""
        months = self.months.get(kind, 0)
        first = add_months(month_start(at), -months) if months else None
        return first if first is not None and first >= _FIRST else None

    def days_of(self, kind: str, project_id: int, own: int | None) -> int | None:
        """The days a conversation is kept when that is asked for; None: as long as the instance says."""
        if kind not in DAYS_KINDS:
            return None
        return min((days for days in (own, self.days.get(project_id)) if days), default=None)

    def floor(self, kind: str, project_id: int, own: int | None, at: datetime) -> datetime | None:
        """The time before which a conversation without a hold keeps nothing at *at*; None: it keeps everything."""
        first = self.first_month(kind, at)
        floors = [_midnight(first)] if first is not None else []
        days = self.days_of(kind, project_id, own)
        if days is not None:
            floors.append(_midnight(at.astimezone(UTC).date() - timedelta(days=days)))
        return max((floor for floor in floors if floor.date() >= _FIRST), default=None)


def instance_months() -> dict[str, int]:
    settings = get_settings()
    return {
        KIND_CHAT: settings.conversation_retention_chat_months,
        KIND_EMAIL: settings.conversation_retention_email_months,
        KIND_MEETING: settings.conversation_retention_meeting_months,
    }


async def rules(session: AsyncSession, project_ids: Collection[int] | None = None) -> Rules:
    """The rules now; with *project_ids*, only those projects' settings are read."""
    return Rules(instance_months(), await ports.facts().retention_days(session, project_ids))


def longest_days(kinds: Collection[str] = DAYS_KINDS) -> int | None:
    """The most days that are still not longer than the instance keeps any of *kinds*; None: no limit."""
    months = [count for kind, count in instance_months().items() if kind in kinds and count]
    return min(months) * 365 // 12 if months else None


def require_shorter(days: int, kinds: Collection[str] = DAYS_KINDS) -> None:
    """422 when *days* is longer than the instance keeps conversations of *kinds*."""
    longest = longest_days(kinds)
    if longest is not None and days > longest:
        raise ValidationError(
            _("This is longer than the instance keeps conversations: at most %(days)s days") % {"days": longest},
            field="conversation_retention_days",
            details={"max_days": longest},
        )


async def floor_of(session: AsyncSession, conversation: Conversation) -> datetime | None:
    """The time before which the conversation keeps nothing now, and stores nothing; None: it keeps everything."""
    if conversation.legal_hold:
        return conversation.retention_floor
    return await floor_without_hold(session, conversation)


async def floor_without_hold(session: AsyncSession, conversation: Conversation) -> datetime | None:
    """As :func:`floor_of`, but a hold changes nothing: it keeps what there is, and brings nothing older."""
    current = await rules(session, {conversation.project_id})
    live = current.floor(
        conversation.kind, conversation.project_id, conversation.conversation_retention_days, datetime.now(UTC)
    )
    return max((floor for floor in (live, conversation.retention_floor) if floor is not None), default=None)


@dataclass(frozen=True, slots=True)
class DaysPreview:
    """What a chat loses with other days: the messages sent before *floor* (None: nothing expires)."""

    floor: datetime | None
    messages: int


async def preview_days(session: AsyncSession, conversation: Conversation, days: int | None) -> DaysPreview:
    """What a run deletes of the conversation when it is kept for *days*.

    A legal hold does not change the answer: the messages go once it is lifted, and whoever may not know of the
    hold must not learn of it here.
    """
    current = await rules(session, {conversation.project_id})
    floor = current.floor(conversation.kind, conversation.project_id, days, datetime.now(UTC))
    if floor is None:
        return DaysPreview(None, 0)
    found = await present(session, conversation.kind, None, id_lower_bound(floor), {conversation.id})
    return DaysPreview(floor, found.get(conversation.id, 0))


def too_old() -> AppError:
    """422 for a transcript of a meeting older than meetings are kept."""
    return AppError(
        code=CODE_TOO_OLD,
        message=_("This meeting is older than Specivo keeps transcripts, so its transcript would be deleted again"),
        status_code=422,
    )


def on_hold() -> AppError:
    """409 for what would delete text a legal hold keeps."""
    return AppError(
        code=CODE_ON_HOLD,
        message=_("A legal hold keeps this conversation: clear the hold before you delete or replace anything in it"),
        status_code=409,
    )


async def kept_from(session: AsyncSession, project_id: int, actor: User) -> AppError:
    """The 409 for *actor*, whom a hold in the project stops: :func:`on_hold`, or without a word of the hold.

    Only who may set holds is told that there is one; anybody else learns whom to ask.
    """
    if await access.may_write(session, actor, project_id, HOLD_PERMISSION):
        return on_hold()
    return AppError(
        code=CODE_KEPT,
        message=_("This can't be deleted or replaced now. Ask somebody who manages the project."),
        status_code=409,
    )


async def check_import(
    session: AsyncSession, conversation: Conversation, said_at: datetime, replaces: bool, actor: User
) -> None:
    """422 for a transcript of a time not kept; 409 for one that would replace the text a legal hold keeps."""
    floor = await floor_of(session, conversation)
    if floor is not None and said_at < floor:
        raise too_old()
    if not replaces or not await _is_held(session, conversation.id):
        return
    stored = select(Passage.id).where(Passage.kind == conversation.kind, Passage.conversation_id == conversation.id)
    if await session.scalar(stored.limit(1)) is not None:
        raise await kept_from(session, conversation.project_id, actor)


async def too_old_to_import(session: AsyncSession, conversation_id: int) -> bool:
    """Whether a transcript of the conversation would be refused as :func:`too_old`."""
    conversation = await session.get_one(Conversation, conversation_id, populate_existing=True)
    floor = await floor_of(session, conversation)
    if floor is None:
        return False
    policy = policy_for(conversation.kind)
    return policy.base_time(await policy.owner(session, conversation)) < floor


async def _is_held(session: AsyncSession, conversation_id: int) -> bool:
    held = select(Conversation.legal_hold).where(Conversation.id == conversation_id).with_for_update()
    return bool(await session.scalar(held))


async def held_among(session: AsyncSession, conversation_ids: Collection[int]) -> set[int]:
    """Those of the conversations with a legal hold.

    Takes no lock: the caller holds what setting one waits for, the row of the
    project or, for a meeting's conversation, of the meeting.
    """
    if not conversation_ids:
        return set()
    stmt = select(Conversation.id).where(id_in(Conversation.id, conversation_ids), Conversation.legal_hold)
    return set(await session.scalars(stmt))


async def refuse_held_project(session: AsyncSession, project_id: int) -> None:
    """409 when a conversation of the project has a legal hold; names the first of them.

    For who deletes a project, under its row lock, which setting a hold waits for.
    """
    stmt = (
        select(Conversation.kind, Conversation.number, func.count().over())
        .where(Conversation.project_id == project_id, Conversation.legal_hold)
        .order_by(Conversation.kind, Conversation.number)
        .limit(HELD_SHOWN)
    )
    rows = (await session.execute(stmt)).all()
    if rows:
        raise AppError(
            code=CODE_ON_HOLD,
            message=_("A legal hold keeps a conversation of this project: clear it before you delete the project"),
            status_code=409,
            details={"held": [{"kind": kind, "number": number} for kind, number, _count in rows], "total": rows[0][2]},
        )


async def refuse_held(session: AsyncSession, conversation_id: int, project_id: int, actor: User) -> None:
    """409 when the conversation has a legal hold; locks it, so none is set until the transaction ends."""
    if await _is_held(session, conversation_id):
        raise await kept_from(session, project_id, actor)


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IdRange:
    """Rows from *lower* (None: the first) up to and without *upper*, by the time in their ids."""

    lower: uuid.UUID | None
    upper: uuid.UUID


@dataclass(frozen=True, slots=True)
class MonthPlan:
    """A month past the retention of its kind."""

    kind: str
    month: date
    #: :data:`DROP`, :data:`HELD` (a held conversation has rows in it) or :data:`BLOCKED` (rows of another
    #: month point into it, ``partitions.blocked_months``).
    action: str
    #: The messages that go: all of them, those of the other conversations, or none.
    messages: int
    #: Every conversation with rows in it, and those with a hold.
    conversation_ids: frozenset[int]
    held_ids: frozenset[int] = frozenset()


@dataclass(slots=True)
class ConversationPlan:
    """A conversation that loses messages one by one: it is kept for fewer days, or shares a month with a held one."""

    conversation_id: int
    kind: str
    project_id: int
    number: int
    messages: int = 0
    ranges: list[IdRange] = field(default_factory=list)


@dataclass(slots=True)
class Plan:
    at: datetime
    months: list[MonthPlan] = field(default_factory=list)
    #: By id.
    conversations: dict[int, ConversationPlan] = field(default_factory=dict)
    #: The new floor of every conversation whose floor moves, by id.
    floors: dict[int, datetime] = field(default_factory=dict)
    #: Requests of clients that go with their messages.
    requests: int = 0

    @property
    def messages(self) -> int:
        """The messages that go; those of a held month are counted with their conversations."""
        dropped = sum(month.messages for month in self.months if month.action == DROP)
        return dropped + sum(conversation.messages for conversation in self.conversations.values())


@dataclass(frozen=True, slots=True)
class _Row:
    id: int
    kind: str
    project_id: int
    number: int
    days: int | None
    held: bool
    floor: datetime | None


async def _conversations(session: AsyncSession, kinds: Collection[str]) -> dict[int, _Row]:
    rows = await session.execute(
        select(
            Conversation.id,
            Conversation.kind,
            Conversation.project_id,
            Conversation.number,
            Conversation.conversation_retention_days,
            Conversation.legal_hold,
            Conversation.retention_floor,
        ).where(Conversation.kind.in_(kinds))
    )
    return {row[0]: _Row(*row) for row in rows.tuples()}


async def make_plan(session: AsyncSession, at: datetime, current: Rules | None = None) -> Plan:
    """What a run at *at* deletes; reads only."""
    current = current or await rules(session)
    kinds = [kind for kind, months in current.months.items() if months or kind in DAYS_KINDS]
    known = await _conversations(session, kinds)
    plan = Plan(at)
    for kind in kinds:
        mine = {cid: row for cid, row in known.items() if row.kind == kind}
        await _plan_months(session, plan, current, kind, mine)
        await _plan_days(session, plan, current, kind, mine)
    for row in known.values():
        floor = None if row.held else current.floor(row.kind, row.project_id, row.days, at)
        if floor is not None and (row.floor is None or row.floor < floor):
            plan.floors[row.id] = floor
    plan.requests = await _requests(session, plan, known)
    return plan


async def _plan_months(session: AsyncSession, plan: Plan, current: Rules, kind: str, known: Mapping[int, _Row]) -> None:
    """The whole months past the instance's retention; in a held one, the other conversations one by one."""
    first = current.first_month(kind, plan.at)
    if first is None:
        return
    months = await partitions.months_before(session, kind, first)
    blocked = (await partitions.blocked_months(session, used=[kind])).get(kind, []) if months else []
    held = {cid for cid, row in known.items() if row.held}
    for month in months:
        lower, upper = month_bounds(month)
        rows = await present(session, kind, lower, upper)
        entry = _month(kind, month, rows, held, blocked=month in blocked)
        plan.months.append(entry)
        if entry.action != HELD:
            continue
        for cid in rows.keys() & known.keys() - held:
            _take(plan, known[cid], rows[cid], IdRange(lower, upper))


def _month(kind: str, month: date, rows: Mapping[int, int], held: Collection[int], *, blocked: bool) -> MonthPlan:
    keeps = frozenset(cid for cid in rows if cid in held)
    action = BLOCKED if blocked else HELD if keeps else DROP
    going = 0 if blocked else sum(count for cid, count in rows.items() if cid not in keeps)
    return MonthPlan(kind, month, action, going, frozenset(rows), keeps)


async def _plan_days(session: AsyncSession, plan: Plan, current: Rules, kind: str, known: Mapping[int, _Row]) -> None:
    """The conversations kept for fewer days, from the first month the instance keeps on."""
    first = current.first_month(kind, plan.at)
    lower = month_bounds(first)[0] if first is not None else None
    by_floor: dict[datetime, list[int]] = {}
    for row in known.values():
        if row.held or current.days_of(kind, row.project_id, row.days) is None:
            continue
        floor = current.floor(kind, row.project_id, row.days, plan.at)
        if floor is not None:
            by_floor.setdefault(floor, []).append(row.id)
    for floor, ids in sorted(by_floor.items()):
        upper = id_lower_bound(floor)
        if lower is not None and upper <= lower:
            continue
        for cid, count in (await present(session, kind, lower, upper, ids)).items():
            _take(plan, known[cid], count, IdRange(lower, upper))


def _take(plan: Plan, row: _Row, messages: int, rows: IdRange) -> None:
    entry = plan.conversations.setdefault(row.id, ConversationPlan(row.id, row.kind, row.project_id, row.number))
    entry.messages += messages
    entry.ranges.append(rows)


async def present(
    session: AsyncSession,
    kind: str,
    lower: uuid.UUID | None,
    upper: uuid.UUID,
    ids: Collection[int] | None = None,
) -> dict[int, int]:
    """The conversations with rows in the range (among *ids*), and how many messages of each.

    History can outlive its passage (a deleted passage of a transcript), so it is asked too. What hangs on a
    passage or on a revision is in the same month.
    """

    def _where(model: Any) -> list[Any]:
        where: list[Any] = [model.kind == kind, model.id < upper]
        if lower is not None:
            where.append(model.id >= lower)
        if ids is not None:
            where.append(id_in(model.conversation_id, ids))
        return where

    counted = await session.execute(
        select(Passage.conversation_id, func.count()).where(*_where(Passage)).group_by(Passage.conversation_id)
    )
    history = await session.scalars(
        union(*(select(model.conversation_id).where(*_where(model)) for model in (PassageRevision, PassageRedaction)))
    )
    return dict.fromkeys(history, 0) | dict(counted.tuples().all())


async def _requests(session: AsyncSession, plan: Plan, known: Mapping[int, _Row]) -> int:
    """How many requests end before the floor their chat has after the run."""
    by_floor: dict[datetime, list[int]] = {}
    for row in known.values():
        floor = plan.floors.get(row.id, row.floor)
        if floor is not None and not row.held:
            by_floor.setdefault(floor, []).append(row.id)
    if not by_floor:
        return 0
    expired = or_(*(and_(id_in(Request.conversation_id, ids), Request.last_at < at) for at, ids in by_floor.items()))
    return int(await session.scalar(select(func.count()).select_from(Request).where(expired)) or 0)
