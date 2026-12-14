"""Scheduling cascade: plan and apply date changes along ``precedes`` relations.

The only writer of cascaded dates. The planning rules are pure functions in
:mod:`specivo.services.scheduling_planner`; this module loads the issues and
relations a change can reach, judges who may move what, and writes the moves.

* :meth:`SchedulingService.plan` computes a :class:`Plan` and writes nothing.
* :meth:`SchedulingService.apply` locks the issues involved (``FOR UPDATE``,
  in id order), plans again and refuses with 409 ``plan_changed`` when the
  result's ``plan_token`` differs from the one the caller was shown, so what
  is applied is exactly what was previewed. Each move is one
  ``IssueService.update_with_journal`` call by the actor, so journal,
  workflow field rules, webhooks and live events behave as for any edit;
  notifications are written once per recipient for the whole cascade
  (``notification_writer.batched``). Why a follower moved is a ``schedule``
  history detail holding the predecessor's (or parent's) key, never note
  text: each reader is shown that key only when they may see the issue
  (``ActivityLookups.schedule_ref``), else a line without it.
* :meth:`SchedulingService.conflicts` lists the ``precedes`` constraints the
  current dates of some issues break.

**All or nothing.** An issue the actor may not edit (``edit_issues``, the
workflow field rules) is listed under ``blocked`` with a reason. For a
service account working for a person, the person must also be active, see
the issue and hold ``edit_issues``, otherwise the issue is ``blocked`` with
``on_behalf_of_not_permitted``. ``apply`` refuses the whole cascade with 403
``cascade_blocked`` while anything is blocked, or while an issue the caller
(or the person) may not see would have to move: never a part of it. Refusals
and errors never name an issue's title, and name keys only of issues the
caller may see. A refusal because the person may not see or edit an issue is
audited (``on_behalf_of_refused``, throttled).

**Hidden issues in a preview.** What a preview shows never depends on the
dates or the closed state of an issue the caller may not see (ADR 0004,
"Scheduling and hidden issues"). The preview plans over the visible issues
only. A visible issue whose new dates could depend on a hidden one (a hidden
predecessor, parent or child anywhere up its chain) is listed in
``may_move`` without dates, whether it would move or not, and its conflicts
are left out. ``hidden_affected`` says whether any hidden issue is reachable
from the requested ones (successors, children, parents, open or closed), not
whether one would move. ``apply`` plans the real graph and keeps the exact
test: it refuses only when a hidden issue would really move.

**Plan token.** :mod:`specivo.services.scheduling_tokens`: a keyed digest of
the visible part of the plan (returned), and one of the hidden part (kept
server-side, compared by ``apply`` only).
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.journal import SCHEDULE_DETAIL, Journal, JournalDetail
from specivo.models.lookups import IssueStatus, StatusCategory
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.schemas.issue import IssueUpdate
from specivo.services import acting_principal, notification_writer, scheduling_tokens
from specivo.services.permission_service import Permission
from specivo.services.scheduling_access import (
    HIDDEN,
    Access,
    View,
    view_of,
)
from specivo.services.scheduling_planner import (
    BECAUSE_FOLLOWS,
    BECAUSE_PARENT,
    CODE_CYCLE,
    CODE_TOO_LARGE,
    MAX_MOVES,
    Change,
    Link,
    Mode,
    Move,
    Node,
    PlanningError,
    Violation,
    plan_cascade,
    violations,
)

logger = logging.getLogger(__name__)

#: Most issues one plan may load (reach, with their parents, children and predecessors).
MAX_LOADED = 5000
#: Rounds of "lock, reload, lock what is new" before ``apply`` gives up as ``plan_changed``.
_LOCK_ROUNDS = 3
#: SQLSTATE of a ``NOWAIT`` lock another transaction holds.
_LOCK_NOT_AVAILABLE = "55P03"

PRECEDES = "precedes"
CODE_PLAN_CHANGED = "plan_changed"
CODE_BLOCKED = "cascade_blocked"

_CLOSED_CATEGORIES = (StatusCategory.done, StatusCategory.closed)


# ---------------------------------------------------------------------------
# Results and errors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlannedMove:
    """One issue's dates before and after, and why it moves (``because_ref`` only when the caller may see it)."""

    issue_id: int
    issue_ref: str
    old_start: date | None
    old_due: date | None
    new_start: date | None
    new_due: date | None
    delta_days: int
    because: str
    because_ref: str | None = None
    delay: int | None = None


@dataclass(frozen=True, slots=True)
class BlockedMove:
    """An issue the cascade would move but the caller (or the person an agent acts for) may not."""

    issue_id: int
    issue_ref: str
    reason: str
    message: str | None = None


@dataclass(frozen=True, slots=True)
class MaybeMove:
    """A visible issue whose new dates depend on issues the caller may not see: shown without dates."""

    issue_id: int
    issue_ref: str


@dataclass(frozen=True, slots=True)
class ScheduleConflict:
    """A ``precedes`` constraint left broken: *successor* starts before ``earliest_start``."""

    predecessor_ref: str
    successor_ref: str
    delay: int | None
    earliest_start: date
    start: date


@dataclass(frozen=True, slots=True)
class Plan:
    """What a cascade does: ``moves`` to write (in order), parents whose derived dates follow, and what blocks it.

    ``may_move`` (previews only) lists visible issues whose new dates depend on
    hidden ones; ``hidden_affected`` says a hidden issue is reachable from the
    requested ones. ``hidden_blocked`` (``apply`` only) says a hidden issue
    would really move; a preview never sets it.
    """

    mode: Mode
    moves: tuple[PlannedMove, ...]
    derived: tuple[PlannedMove, ...]
    blocked: tuple[BlockedMove, ...]
    may_move: tuple[MaybeMove, ...]
    hidden_affected: bool
    conflicts_remaining: tuple[ScheduleConflict, ...]
    plan_token: str
    hidden_blocked: bool = False

    @property
    def applicable(self) -> bool:
        """Whether ``apply`` may write it: nothing blocked (in a preview: nothing visible blocked)."""
        return not self.blocked and not self.hidden_blocked


class SchedulingError(AppError):
    """422 ``scheduling_cycle`` or ``cascade_too_large``; ``details`` name only issues the caller may see."""

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(code=code, message=message, status_code=422, details=details)


class PlanChangedError(AppError):
    """409: the issues changed since the plan was shown; plan again."""

    def __init__(self) -> None:
        super().__init__(
            code=CODE_PLAN_CHANGED,
            message=_("The issues changed while this change was being planned. Plan it again."),
            status_code=409,
        )


class CascadeBlockedError(AppError):
    """403: the cascade would move issues the caller, or the person an agent acts for, may not edit."""

    def __init__(self, plan: Plan) -> None:
        super().__init__(
            code=CODE_BLOCKED,
            message=_("This change would move issues you may not edit. Nothing was changed."),
            status_code=403,
            details={
                "blocked": [{"issue": b.issue_ref, "reason": b.reason} for b in plan.blocked],
                "hidden_blocked": plan.hidden_blocked,  # a flag: never how many
            },
        )


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Loaded:
    """The issues and ``precedes`` relations a plan works on."""

    issues: dict[int, Issue] = field(default_factory=dict)
    closed: set[int] = field(default_factory=set)
    relations: dict[int, IssueRelation] = field(default_factory=dict)

    def nodes(self, *, only: set[int] | None = None, open_ids: set[int] | frozenset[int] = frozenset()) -> list[Node]:
        """The planner's nodes: of *only* when given; *open_ids* count as open whatever their status."""
        return [
            Node(i.id, i.start_date, i.due_date, i.parent_id, i.id in self.closed and i.id not in open_ids)
            for i in self.issues.values()
            if only is None or i.id in only
        ]

    def links(self, *, only: set[int] | None = None) -> list[Link]:
        """The planner's links: between issues of *only* when given."""
        # Sorted: load order follows the walk, which hidden paths can change; ties must not.
        rows = sorted(self._relations(only, both=True), key=lambda r: (r.issue_from_id, r.issue_to_id, r.id))
        return [Link(r.issue_from_id, r.issue_to_id, r.delay) for r in rows]

    def _relations(self, only: set[int] | None, *, both: bool) -> list[IssueRelation]:
        """Relations with both ends in *only* (*both*), or with an end outside it (not *both*)."""
        if only is None:
            return list(self.relations.values()) if both else []
        return [r for r in self.relations.values() if ({r.issue_from_id, r.issue_to_id} <= only) == both]

    def _issue_rows(self, ids: Iterable[int], *, versions: bool = True) -> list[list]:
        """The planner's inputs of *ids* (and each ``lock_version`` with *versions*)."""
        return sorted(
            [i.id, _iso(i.start_date), _iso(i.due_date), i.parent_id, i.id in self.closed]
            + ([i.lock_version] if versions else [])
            for i in (self.issues[issue_id] for issue_id in ids)
        )

    @staticmethod
    def _relation_rows(relations: Iterable[IssueRelation]) -> list[list]:
        return sorted([r.id, r.issue_from_id, r.issue_to_id, r.delay] for r in relations)

    def token(self, changes: Sequence[Change], mode: Mode, shown: set[int]) -> str:
        """The plan token: the visible issues the preview reads (``View.shown``) and the relations between them."""
        return scheduling_tokens.plan_token(
            {
                "mode": str(mode),
                "changes": sorted([c.issue_id, _iso(c.start), _iso(c.due)] for c in changes),
                "issues": self._issue_rows(shown & self.issues.keys()),
                "relations": self._relation_rows(self._relations(shown, both=True)),
            }
        )

    def hidden_digest(self, shown: set[int]) -> str:
        """The digest of every other loaded issue and relation (never returned): hidden ones, and
        visible ones the preview does not read (they are in the graph only through hidden issues).

        Only what the planner reads: an unrelated edit of a hidden issue (its title, say) must not
        turn an apply into ``plan_changed``, or a refused apply would report hidden activity.
        """
        return scheduling_tokens.hidden_digest(
            {
                "issues": self._issue_rows(self.issues.keys() - shown, versions=False),
                "relations": self._relation_rows(self._relations(shown, both=False)),
            }
        )


def _too_large() -> SchedulingError:
    return SchedulingError(
        CODE_TOO_LARGE, _("This change would move too many issues at once."), {"max_moves": MAX_MOVES}
    )


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _fetch(session: AsyncSession, loaded: Loaded, ids: Iterable[int]) -> None:
    """Load the issues of *ids* not loaded yet (fresh from the database) with their closed state."""
    wanted = sorted(set(ids) - loaded.issues.keys())
    if not wanted:
        return
    stmt = (
        select(Issue, IssueStatus.category)
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(id_in(Issue.id, wanted))
        .execution_options(populate_existing=True)
    )
    for issue, category in (await session.execute(stmt)).all():
        loaded.issues[issue.id] = issue
        if category in _CLOSED_CATEGORIES:
            loaded.closed.add(issue.id)
    if len(loaded.issues) > MAX_LOADED:
        raise _too_large()


async def _expand(session: AsyncSession, loaded: Loaded, batch: set[int]) -> set[int]:
    """Load what *batch* touches; return the issues to expand next (successors, parents, children)."""
    rows = await session.execute(
        select(IssueRelation)
        .where(
            IssueRelation.relation_type == PRECEDES,
            or_(id_in(IssueRelation.issue_from_id, batch), id_in(IssueRelation.issue_to_id, batch)),
        )
        .execution_options(populate_existing=True)
    )
    successors: set[int] = set()
    predecessors: set[int] = set()
    for relation in rows.scalars():
        loaded.relations[relation.id] = relation
        if relation.issue_from_id in batch:
            successors.add(relation.issue_to_id)
        if relation.issue_to_id in batch:
            predecessors.add(relation.issue_from_id)
    children = set((await session.execute(select(Issue.id).where(id_in(Issue.parent_id, batch)))).scalars())
    parents = {loaded.issues[i].parent_id for i in batch if i in loaded.issues} - {None}
    await _fetch(session, loaded, predecessors)  # constraints only: not expanded unless reached otherwise
    return successors | children | {p for p in parents if p is not None}


async def load_graph(session: AsyncSession, seed_ids: Iterable[int]) -> Loaded:
    """Everything a change of *seed_ids* can reach, with each reached issue's parent, children and predecessors."""
    loaded = Loaded()
    expanded: set[int] = set()
    frontier = set(seed_ids)
    while frontier:
        await _fetch(session, loaded, frontier)
        expanded |= frontier
        frontier = await _expand(session, loaded, frontier) - expanded
    return loaded


async def _lock(session: AsyncSession, ids: Iterable[int], *, wait: bool) -> None:
    """Lock the rows of *ids* ``FOR UPDATE`` in id order, so overlapping cascades queue instead of deadlocking.

    Only the first round may wait. Rows found later can have lower ids than
    rows already held, which breaks the global order; they are taken with
    ``NOWAIT`` in a savepoint, and a row another cascade holds makes the
    plan ``plan_changed`` (preview again) instead of risking a deadlock.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return
    stmt = select(Issue.id).where(id_in(Issue.id, wanted)).order_by(Issue.id)
    if wait:
        await session.execute(stmt.with_for_update())
        return
    try:
        async with session.begin_nested():
            await session.execute(stmt.with_for_update(nowait=True))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
            raise
        raise PlanChangedError() from exc


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class SchedulingService:
    """Plan, apply and check date cascades along ``precedes`` relations."""

    async def plan(
        self, session: AsyncSession, actor: User, changes: Sequence[Change], mode: Mode | str = Mode.PUSH
    ) -> Plan:
        """The preview of *changes* for *actor*; writes nothing.

        Shows only what does not depend on issues *actor* may not see (see the
        module docstring) and keeps the hidden part of the plan for
        :meth:`apply`. Raises ``NotFoundError`` for a requested issue *actor*
        may not see, ``SchedulingError`` for a cycle or a cascade over the cap.
        """
        mode = Mode(mode)
        access = await Access(session, actor).start()
        await self._check_requested(session, access, changes)
        loaded = await load_graph(session, [c.issue_id for c in changes])
        view = await view_of(access, loaded, {c.issue_id for c in changes})
        plan = await self._preview(access, loaded, changes, mode, view)
        await scheduling_tokens.remember_hidden(actor.id, plan.plan_token, loaded.hidden_digest(view.shown))
        return plan

    async def apply(
        self,
        session: AsyncSession,
        actor: User,
        changes: Sequence[Change],
        mode: Mode | str,
        plan_token: str,
    ) -> Plan:
        """Write the plan of *changes* when it still has *plan_token*; all or nothing.

        Raises ``PlanChangedError`` (409) when the issues changed since the
        preview (its hidden part included), ``CascadeBlockedError`` (403) when
        it would move an issue the actor or the person it acts for may not
        edit, or one they may not see, and what :meth:`plan` raises. Returns
        the plan that was written.
        """
        mode = Mode(mode)
        access = await Access(session, actor).start()
        await self._check_requested(session, access, changes)
        loaded = await self._load_locked(session, [c.issue_id for c in changes])
        view = await view_of(access, loaded, {c.issue_id for c in changes})
        # In this order, so that nothing but a write tells about hidden issues: the token before any
        # planning, then what the preview showed (its blockers), and only then the real graph, whose
        # refusals all read alike (``hidden_blocked``): no cycle or size error from hidden issues.
        token = loaded.token(changes, mode, view.shown)
        if not hmac.compare_digest(token, plan_token) or not await scheduling_tokens.hidden_unchanged(
            actor.id, token, loaded.hidden_digest(view.shown)
        ):
            raise PlanChangedError()
        shown = await self._preview(access, loaded, changes, mode, view)
        if shown.blocked:
            await self._audit_refusal(session, access, shown, loaded, [])
            raise CascadeBlockedError(replace(shown, may_move=()))
        try:
            plan, hidden_moves = await self._exact(access, loaded, changes, mode, view)
        except SchedulingError, OverflowError:
            # The visible plan went through, so a hidden issue is why: the same answer as a hidden move.
            raise CascadeBlockedError(replace(shown, may_move=(), hidden_blocked=True)) from None
        if not plan.applicable:
            await self._audit_refusal(session, access, plan, loaded, hidden_moves)
            raise CascadeBlockedError(plan)
        await self._write(session, access, plan, loaded, [c.issue_id for c in changes])
        return plan

    async def cascade_new_relation(
        self, session: AsyncSession, actor: User, predecessor: Issue, *, held: Iterable[int] = ()
    ) -> Plan:
        """Move what a new ``precedes`` relation from *predecessor* now requires, in ``push`` mode.

        The relation is already flushed. All or nothing like :meth:`apply`,
        but a cascade the actor may not fully write moves nothing (the
        relation stays, the broken constraint shows as a conflict) instead
        of refusing the relation. A cycle through parents and children, or
        a cascade over the cap, is raised (``SchedulingError``), so the
        relation is refused. *held* are issues the caller already locked
        (the relation's two ends): every other issue is then taken without
        waiting, and one another transaction holds is ``plan_changed``
        instead of a lock wait out of id order (a deadlock).
        """
        changes = [Change(predecessor.id)]
        access = await Access(session, actor).start()
        loaded = await self._load_locked(session, [predecessor.id], held=set(held))
        view = await view_of(access, loaded, {predecessor.id})
        plan, _hidden = await self._exact(access, loaded, changes, Mode.PUSH, view)
        if plan.moves and plan.applicable:
            await self._write(session, access, plan, loaded, [predecessor.id])
        return plan

    async def conflicts(self, session: AsyncSession, actor: User, issue_ids: Iterable[int]) -> list[ScheduleConflict]:
        """The ``precedes`` constraints of *issue_ids* (as predecessor or successor) their dates break now.

        Only constraints whose two issues *actor* may see are listed.
        """
        ids = set(issue_ids)
        if not ids:
            return []
        loaded = Loaded()
        rows = await session.execute(
            select(IssueRelation).where(
                IssueRelation.relation_type == PRECEDES,
                or_(id_in(IssueRelation.issue_from_id, ids), id_in(IssueRelation.issue_to_id, ids)),
            )
        )
        for relation in rows.scalars():
            loaded.relations[relation.id] = relation
        ends = {r.issue_from_id for r in loaded.relations.values()} | {r.issue_to_id for r in loaded.relations.values()}
        await _fetch(session, loaded, ends)
        access = await Access(session, actor).start()
        return await self._conflicts(access, loaded, violations(loaded.nodes(), loaded.links()))

    # ------------------------------------------------------------------
    # Steps
    # ------------------------------------------------------------------

    @staticmethod
    async def _check_requested(session: AsyncSession, access: Access, changes: Sequence[Change]) -> None:
        """Every requested issue exists, is requested once, and the caller may see and edit it.

        404 for an issue the actor may not see; 403 ``permission_denied``
        without ``edit_issues`` on it; for an agent working for a person, the
        person must see it and hold ``edit_issues`` too (403
        ``on_behalf_of_not_permitted``, audited); 422 when the dates the
        issue would end up with have the start after the due date.
        """
        if not changes:
            raise ValidationError(_("No change was requested."), field="changes")
        ids = [c.issue_id for c in changes]
        if len(set(ids)) != len(ids):
            raise ValidationError(_("An issue is requested more than once."), field="changes")
        for index, change in enumerate(changes):
            issue = await session.get(Issue, change.issue_id)
            if issue is None or not await access.actor_sees(issue):
                raise NotFoundError(_("Issue not found"))
            if not await access.actor_may_edit(issue.project_id):
                raise PermissionDeniedError(_("You do not have permission to edit issues in this project"))
            await acting_principal.require(
                session,
                access.actor,
                Permission.EDIT_ISSUES,
                issue.project_id,
                [("issue", issue.id)],
                check_actor=False,
            )
            _check_order(issue, change, index)

    @staticmethod
    async def _load_locked(session: AsyncSession, seed_ids: list[int], *, held: set[int] | None = None) -> Loaded:
        """Load the graph with every issue in it locked; a graph that keeps growing is ``plan_changed``.

        With *held* (rows the transaction locked already) nothing more is waited for (see :func:`_lock`).
        """
        locked: set[int] = set(held or ())
        for _round in range(_LOCK_ROUNDS):
            loaded = await load_graph(session, seed_ids)
            new = loaded.issues.keys() - locked
            if not new:
                return loaded
            await _lock(session, new, wait=not locked)
            locked |= new
        raise PlanChangedError()

    async def _preview(self, access: Access, loaded: Loaded, changes: Sequence[Change], mode: Mode, view: View) -> Plan:
        """Plan over the visible issues only, and leave out what a hidden issue could change."""
        try:
            draft = plan_cascade(loaded.nodes(only=view.visible), loaded.links(only=view.visible), changes, mode)
        except PlanningError as exc:
            raise await self._planning_error(access, loaded, exc) from None
        moves, blocked, _hidden = await self._judge(
            access, loaded, [m for m in draft.moves if m.issue_id not in view.unsure]
        )
        derived = [await self._planned(access, loaded, m) for m in draft.derived if m.issue_id not in view.unsure]
        sure = [v for v in draft.violations if not {v.predecessor_id, v.successor_id} & view.unsure]
        return Plan(
            mode=mode,
            moves=tuple(moves),
            derived=tuple(derived),
            blocked=tuple(blocked),
            may_move=_may_move(loaded, view),
            hidden_affected=view.hidden_affected,
            conflicts_remaining=tuple(await self._conflicts(access, loaded, sure)),
            plan_token=loaded.token(changes, mode, view.shown),
        )

    async def _exact(
        self, access: Access, loaded: Loaded, changes: Sequence[Change], mode: Mode, view: View
    ) -> tuple[Plan, list[int]]:
        """The real plan over every loaded issue, and the hidden issues it would move (what ``apply`` judges)."""
        try:
            draft = plan_cascade(loaded.nodes(), loaded.links(), changes, mode)
        except PlanningError as exc:
            raise await self._planning_error(access, loaded, exc) from None
        moves, blocked, hidden = await self._judge(access, loaded, draft.moves)
        derived = [await self._shown(access, loaded, m) for m in draft.derived]
        plan = Plan(
            mode=mode,
            moves=tuple(moves),
            derived=tuple(m for m in derived if m is not None),
            blocked=tuple(blocked),
            may_move=(),
            hidden_affected=view.hidden_affected,
            conflicts_remaining=tuple(await self._conflicts(access, loaded, draft.violations)),
            plan_token=loaded.token(changes, mode, view.shown),
            hidden_blocked=bool(hidden),
        )
        return plan, hidden

    async def _judge(
        self, access: Access, loaded: Loaded, found: Iterable[Move]
    ) -> tuple[list[PlannedMove], list[BlockedMove], list[int]]:
        """The moves that may be written, the visible ones that may not, and the hidden ones (ids)."""
        moves: list[PlannedMove] = []
        blocked: list[BlockedMove] = []
        hidden: list[int] = []
        for move in found:
            issue = loaded.issues[move.issue_id]
            refusal = await access.refusal(issue, move)
            if refusal is None:
                moves.append(await self._planned(access, loaded, move))
            elif refusal[0] == HIDDEN:
                hidden.append(issue.id)
            else:
                blocked.append(BlockedMove(issue.id, issue.display_key, refusal[0], refusal[1]))
        return moves, blocked, hidden

    async def _planned(self, access: Access, loaded: Loaded, move: Move) -> PlannedMove:
        because_ref = None
        if move.because.issue_id is not None:
            other = loaded.issues.get(move.because.issue_id)
            if other is not None and await access.sees(other):
                because_ref = other.display_key
        return PlannedMove(
            issue_id=move.issue_id,
            issue_ref=loaded.issues[move.issue_id].display_key,
            old_start=move.old_start,
            old_due=move.old_due,
            new_start=move.new_start,
            new_due=move.new_due,
            delta_days=move.delta_days,
            because=move.because.kind,
            because_ref=because_ref,
            # The delay of a relation to a hidden issue would tell its dates: shown only with the issue.
            delay=move.because.delay if because_ref is not None else None,
        )

    async def _shown(self, access: Access, loaded: Loaded, move: Move) -> PlannedMove | None:
        issue = loaded.issues[move.issue_id]
        return await self._planned(access, loaded, move) if await access.sees(issue) else None

    @staticmethod
    async def _conflicts(access: Access, loaded: Loaded, found: Iterable[Violation]) -> list[ScheduleConflict]:
        out: list[ScheduleConflict] = []
        for violation in found:
            pred, succ = loaded.issues[violation.predecessor_id], loaded.issues[violation.successor_id]
            if await access.sees(pred) and await access.sees(succ):
                out.append(
                    ScheduleConflict(
                        pred.display_key, succ.display_key, violation.delay, violation.earliest_start, violation.start
                    )
                )
        return out

    @staticmethod
    async def _planning_error(access: Access, loaded: Loaded, exc: PlanningError) -> SchedulingError:
        if exc.code == CODE_TOO_LARGE:
            return _too_large()
        shown: list[str] = []
        hidden = False
        for issue_id in exc.issue_ids:
            issue = loaded.issues.get(issue_id)
            if issue is not None and await access.sees(issue):
                shown.append(issue.display_key)
            else:
                hidden = True
        message = _(
            "These issues follow each other in a cycle through their parents, so their dates cannot be planned."
        )
        # Whether a hidden issue is on the cycle, never how many.
        return SchedulingError(CODE_CYCLE, message, {"issues": shown, "hidden": hidden})

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    async def _write(
        self, session: AsyncSession, access: Access, plan: Plan, loaded: Loaded, requested: Sequence[int]
    ) -> None:
        """Write every move of *plan* (applicable) through ``update_with_journal``, in one savepoint."""
        if not plan.moves:
            return
        from specivo.services.issue_service import IssueService

        issues = IssueService()
        async with session.begin_nested(), notification_writer.batched(session):
            for move in plan.moves:
                issue = loaded.issues[move.issue_id]
                data = IssueUpdate(start_date=move.new_start, due_date=move.new_due, lock_version=issue.lock_version)
                _, journal = await issues.update_with_journal(session, issue, data, access.actor)
                detail = _reason_detail(journal, move)
                if detail is not None:
                    session.add(detail)
            await session.flush()
        await self._audit_applied(session, access, plan, requested)

    @staticmethod
    async def _audit_refusal(
        session: AsyncSession, access: Access, plan: Plan, loaded: Loaded, hidden_moves: Sequence[int]
    ) -> None:
        """An agent refused because of the person it acts for is audited like any on-behalf-of refusal.

        That covers an issue the person may not see but the agent may: it is
        counted as hidden in the refusal, and audited as
        ``on_behalf_of_not_permitted``.
        """
        principal = acting_principal.principal_for(access.actor.id)
        if principal is None or not principal.acts_for_someone_else:
            return
        found = await _person_refusal(access, plan, loaded, hidden_moves)
        if found is not None:
            code, project_id = found
            await acting_principal.audit_refusal(
                session, access.actor, principal, Permission.EDIT_ISSUES, project_id, code
            )

    @staticmethod
    async def _audit_applied(session: AsyncSession, access: Access, plan: Plan, requested: Sequence[int]) -> None:
        from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

        principal = acting_principal.principal_for(access.actor.id)
        details: dict = {
            "mode": str(plan.mode),
            "moved": len(plan.moves),
            "moved_ids": sorted(m.issue_id for m in plan.moves),
            "requested": sorted(requested),
        }
        if principal is not None and principal.acts_for_someone_else:
            details["on_behalf_of"] = principal.on_behalf_of_id
        elif principal is not None and principal.autonomous:
            details["autonomous"] = True
        first = await session.get(Issue, plan.moves[0].issue_id)
        await SecurityAuditService().log_event(
            session,
            AuditEvent.SCHEDULE_APPLIED,
            user_id=access.actor.id,
            resource_type="issue",
            resource_id=plan.moves[0].issue_id,
            project_id=first.project_id if first is not None else None,
            details=details,
        )


def _may_move(loaded: Loaded, view: View) -> tuple[MaybeMove, ...]:
    """The reached visible issues whose dates depend on hidden ones, but not a closed leaf (it never moves)."""
    parents = {i.parent_id for i in loaded.issues.values()}
    return tuple(
        MaybeMove(issue_id, loaded.issues[issue_id].display_key)
        for issue_id in sorted(view.unsure & view.reached)
        if issue_id not in loaded.closed or issue_id in parents
    )


async def _person_refusal(
    access: Access, plan: Plan, loaded: Loaded, hidden_moves: Sequence[int]
) -> tuple[str, int] | None:
    """The on-behalf-of code of a refused apply and the project it names, or None when the person is not why."""
    if access.person_inactive:  # whatever else refused it: an inactive person sees nothing
        first = next(iter([*(b.issue_id for b in plan.blocked), *hidden_moves]), None)
        if first is not None:
            return acting_principal.CODE_INACTIVE, loaded.issues[first].project_id
    for code in (acting_principal.CODE_INACTIVE, acting_principal.CODE_NOT_PERMITTED):
        for blocked in plan.blocked:
            if blocked.reason == code:
                return code, loaded.issues[blocked.issue_id].project_id
    for issue_id in hidden_moves:
        issue = loaded.issues[issue_id]
        if await access.actor_sees(issue):  # hidden from the person only
            return acting_principal.CODE_NOT_PERMITTED, issue.project_id
    return None


def _check_order(issue: Issue, change: Change, index: int) -> None:
    """Refuse a requested change that leaves *issue* starting after it is due (422, naming the date sent)."""
    start = change.start if change.start is not None else issue.start_date
    due = change.due if change.due is not None else issue.due_date
    if start is not None and due is not None and start > due:
        name = "start_date" if change.start is not None else "due_date"
        raise ValidationError(_("The start date would be after the due date."), field=f"changes.{index}.{name}")


def _reason_detail(journal: Journal | None, move: PlannedMove) -> JournalDetail | None:
    """Why a follower moved, as a history detail: the key is shown per reader, never baked into the note."""
    if journal is None or move.because not in (BECAUSE_FOLLOWS, BECAUSE_PARENT):
        return None
    return JournalDetail(
        journal_id=journal.id,
        property=SCHEDULE_DETAIL,
        prop_key="parent" if move.because == BECAUSE_PARENT else "follows",
        old_value=str(move.delay) if move.delay else None,
        new_value=move.because_ref,
    )
