"""Meeting proposals: propose a summary, decisions, action items and links from passages; accept or reject them.

The router (or MCP tool) has found the meeting as every meetings route does
(``meeting_lookup.find_meeting``: 404 for a meeting the caller may not open,
which for an agent acting for a person means both may), with
``manage_meetings`` for propose, accept and reject (403) and
``view_meetings`` for the list.

Propose (:meth:`MeetingProposalService.propose`)
    Only an agent proposes here: a write through an API key (REST or MCP),
    origin ``agent``. A person signed in records the item directly instead
    (403 ``proposal_needs_agent``); the project's own model proposes with
    origin ``llm`` from its run. The "on behalf of" guard runs for the
    meeting (``acting_principal.require``: the agent's person must hold
    ``manage_meetings`` and open the meeting), then the meeting's row lock
    with the visibility check again under it. Each item is then checked on
    its own (``meeting_proposal_payloads``: schema, sizes, cleaning), then
    against the meeting: every cited passage must exist, a ``quote`` must be
    a literal excerpt of them, a link's target must be visible to the
    proposer and its person, an action item's assignee must be a user they
    may name. An item that fails is ``dropped`` with the reason; the others
    are stored. A meeting holds at most
    :data:`~specivo.services.meeting_proposal_payloads.OPEN_PROPOSALS_MAX`
    open proposals; items past it are dropped (``too_many_open_proposals``).
    Nothing else changes: no decision, action item, link or summary. The
    meeting's organisers (its author when it has none) get one notification
    per batch that stored anything.

Accept, reject (:mod:`specivo.services.meeting_proposal_accept`)
    A person signed in with ``manage_meetings``; through an API key (or a
    login token) only when the project setting ``ai_agent_confirm`` is on,
    and never through the key that proposed it (403
    ``agent_accept_not_allowed``). A proposal is decided once: 409
    ``already_decided``.

Every write runs ``acting_principal.require`` through ``meeting_access.guard``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.meeting import ROLE_ORGANIZER, Meeting, MeetingParticipant
from specivo.models.meeting_proposal import KIND_ACTION_ITEM, KIND_LINK, STATUS_PROPOSED, MeetingProposal
from specivo.models.provenance import ORIGIN_AGENT
from specivo.services import (
    acting_principal,
    meeting_notifications,
    meeting_participants,
    meeting_proposal_redaction,
    nameable_users,
)
from specivo.services import meeting_proposal_payloads as payloads
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_link_service import resolve_target
from specivo.services.meeting_visibility import reader_ids
from specivo.services.permission_service import Permission
from specivo.services.provenance import Stamp, stamp

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.api import PassageRef
    from specivo.models.user import User

CODE_NEEDS_AGENT = "proposal_needs_agent"
STATUS_STORED = "proposed"
STATUS_DROPPED = "dropped"


@dataclass(frozen=True, slots=True)
class ItemOutcome:
    """What became of one item of a batch: ``proposed`` with its row, or ``dropped`` with a reason."""

    index: int
    status: str
    kind: str | None = None
    proposal: MeetingProposal | None = None
    reason: str | None = None
    message: str | None = None


class _DroppedError(Exception):
    """An item that fails a check against the meeting (not raised out of this module)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def proposal_not_found() -> NotFoundError:
    return NotFoundError(_("Proposal not found"))


async def get_proposal(session: AsyncSession, meeting: Meeting, proposal_id: int) -> MeetingProposal:
    """Proposal *proposal_id* of *meeting*, read afresh; 404 for a missing one and one of another meeting alike."""
    proposal = await session.scalar(
        select(MeetingProposal)
        .where(MeetingProposal.id == proposal_id, MeetingProposal.meeting_id == meeting.id)
        .execution_options(populate_existing=True)
    )
    if proposal is None:
        raise proposal_not_found()
    return proposal


async def open_count(session: AsyncSession, meeting: Meeting) -> int:
    """How many proposals of *meeting* are still open."""
    count = await session.scalar(
        select(func.count())
        .select_from(MeetingProposal)
        .where(MeetingProposal.meeting_id == meeting.id, MeetingProposal.status == STATUS_PROPOSED)
    )
    return int(count or 0)


def proposer_columns(made: Stamp) -> dict[str, Any]:
    """The ``proposed_*`` columns of a proposal from the stamp of the write."""
    return {
        "origin": made.origin,
        "origin_detail": made.origin_detail,
        "proposed_by_id": made.created_by_id,
        "proposed_via_api_key_id": made.created_via_api_key_id,
        "proposed_agent_session_id": made.created_agent_session_id,
        "proposed_on_behalf_of_id": made.created_on_behalf_of_id,
        "proposed_autonomous": made.created_autonomous,
    }


def _agent_stamp(actor: User) -> Stamp:
    """The stamp of an agent proposing; 403 ``proposal_needs_agent`` for a person signed in."""
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        raise AppError(
            code=CODE_NEEDS_AGENT,
            message=_("Proposals come from an agent or the project's model; record the item directly instead"),
            status_code=403,
        )
    made = stamp(actor)
    if made.origin != ORIGIN_AGENT:  # pragma: no cover - a key principal always stamps "agent"
        raise AppError(code=CODE_NEEDS_AGENT, message=_("Proposals come from an agent"), status_code=403)
    return made


class _Checker:
    """The checks of a batch's items against the meeting, with what they share read once."""

    def __init__(self, session: AsyncSession, actor: User, passages: dict[int, PassageRef], redacted: set[int]) -> None:
        self.session = session
        self.actor = actor
        self.passages = passages
        #: The lineage of the meeting's current redactions.
        self.redacted = redacted

    async def check(self, item: payloads.CleanItem) -> None:
        self._passages(item)
        if self.redacted.intersection(item.passage_numbers):
            raise _DroppedError(payloads.DROP_PASSAGE_REDACTED, "A cited passage is redacted")
        if item.quote is not None:
            self._quote(item)
        if item.kind == KIND_LINK:
            await self._target(item.payload["target"])
        if item.kind == KIND_ACTION_ITEM and item.payload.get("assignee"):
            await self._assignee(item.payload["assignee"])

    def _passages(self, item: payloads.CleanItem) -> None:
        missing = [n for n in item.passage_numbers if n not in self.passages]
        if missing:
            named = ", ".join(f"p{n}" for n in missing[:5])
            raise _DroppedError(payloads.DROP_PASSAGE_NOT_FOUND, f"The meeting has no passage {named}")

    def _quote(self, item: payloads.CleanItem) -> None:
        cited = sorted((self.passages[n] for n in item.passage_numbers), key=_reading_order)
        # A quote may run across passages only where they follow each other in the transcript.
        if not any(payloads.quote_in_passages(item.quote or "", (p.text for p in run)) for run in _runs(cited)):
            raise _DroppedError(
                payloads.DROP_QUOTE_NOT_IN_PASSAGES, "The quote is not an excerpt of the cited passages"
            )

    async def _target(self, target: str) -> None:
        if not await target_visible(self.session, self.actor, target):
            raise _DroppedError(payloads.DROP_TARGET_NOT_FOUND, "The link target was not found")

    async def _assignee(self, login: str) -> None:
        try:
            await meeting_participants.user_ids_by_login(self.session, self.actor, [login])
        except ValidationError:
            raise _DroppedError(payloads.DROP_ASSIGNEE_NOT_FOUND, "The assignee is not a user you may name") from None


async def target_visible(session: AsyncSession, reader: User, target: str) -> bool:
    """Whether the issue or page *target* names exists and *reader*, and the person an agent acts for, see it."""
    for viewer in await nameable_users.viewers(session, reader):
        try:
            await resolve_target(session, viewer, target)
        except NotFoundError, ValidationError:
            return False
    return True


def _reading_order(passage: PassageRef) -> tuple[int, int]:
    return (passage.position if passage.position is not None else passage.number, passage.number)


def _runs(cited: list[PassageRef]) -> list[list[PassageRef]]:
    """*cited* (in reading order) split into runs of passages next to each other."""
    runs: list[list[PassageRef]] = []
    for passage in cited:
        if runs and _reading_order(passage)[0] == _reading_order(runs[-1][-1])[0] + 1:
            runs[-1].append(passage)
        else:
            runs.append([passage])
    return runs


def _cited_numbers(items: Sequence[Any]) -> set[int]:
    """Every passage number the raw *items* cite, for one read of the passages (bad values are skipped)."""
    numbers: set[int] = set()
    for item in items:
        cited = item.get("passage_numbers") if isinstance(item, dict) else None
        if isinstance(cited, list):
            numbers.update(n for n in cited[: payloads.CITED_MAX] if isinstance(n, int) and not isinstance(n, bool))
    return {n for n in numbers if 0 < n < 2**31}


class MeetingProposalService:
    """See the module docstring."""

    async def propose(
        self, session: AsyncSession, meeting: Meeting, items: Sequence[Any], actor: User
    ) -> list[ItemOutcome]:
        """Store the valid items of *items* as proposals of *meeting*; one outcome per item, in order."""
        if len(items) > payloads.BATCH_MAX:
            raise ValidationError(_("At most %(n)d items in one batch") % {"n": payloads.BATCH_MAX}, field="items")
        made = _agent_stamp(actor)
        await guard(session, actor, Permission.MANAGE_MEETINGS, meeting.project_id, meeting=meeting)
        await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
        room = payloads.OPEN_PROPOSALS_MAX - await open_count(session, meeting)
        # A meeting at its cap drops every item: no passage is read for them.
        cited = _cited_numbers(items) if room > 0 else set()
        passages = await conversations.passages_by_numbers(
            session, meeting.conversation_id, conversations.KIND_MEETING, cited
        )
        redacted = await meeting_proposal_redaction.redacted_lineage(session, meeting.conversation_id)
        checker = _Checker(session, actor, passages, redacted)
        outcomes: list[ItemOutcome] = []
        for index, raw in enumerate(items):
            outcome = await self._one(session, meeting, checker, index, raw, made, room)
            room -= outcome.status == STATUS_STORED
            outcomes.append(outcome)
        stored = [o for o in outcomes if o.status == STATUS_STORED]
        if stored:
            await session.flush()
            await self._notify(session, meeting, actor)
        return outcomes

    async def _one(
        self,
        session: AsyncSession,
        meeting: Meeting,
        checker: _Checker,
        index: int,
        raw: Any,
        made: Stamp,
        room: int,
    ) -> ItemOutcome:
        try:
            item = payloads.clean_item(raw)
        except payloads.PayloadError as exc:
            kind = raw.get("kind") if isinstance(raw, dict) and isinstance(raw.get("kind"), str) else None
            return ItemOutcome(index, STATUS_DROPPED, kind if kind in payloads.PAYLOAD_SCHEMAS else None,
                               reason=payloads.DROP_INVALID, message=str(exc))  # fmt: skip
        if room <= 0:
            return ItemOutcome(
                index,
                STATUS_DROPPED,
                item.kind,
                reason=payloads.DROP_TOO_MANY_OPEN,
                message=f"The meeting already holds {payloads.OPEN_PROPOSALS_MAX} open proposals",
            )
        try:
            await checker.check(item)
        except _DroppedError as exc:
            return ItemOutcome(index, STATUS_DROPPED, item.kind, reason=exc.reason, message=exc.message)
        proposal = MeetingProposal(
            meeting_id=meeting.id,
            kind=item.kind,
            payload=item.payload,
            passage_numbers=item.passage_numbers,
            quote=item.quote,
            **proposer_columns(made),
        )
        session.add(proposal)
        return ItemOutcome(index, STATUS_STORED, item.kind, proposal=proposal)

    async def _notify(self, session: AsyncSession, meeting: Meeting, actor: User) -> None:
        """One notification to the meeting's organisers (its author when it has none) for the batch."""
        rows = await session.execute(
            select(MeetingParticipant.user_id).where(
                MeetingParticipant.meeting_id == meeting.id,
                MeetingParticipant.role == ROLE_ORGANIZER,
                MeetingParticipant.user_id.is_not(None),
            )
        )
        organisers = {uid for uid in rows.scalars() if uid is not None}
        if not organisers and meeting.author_id is not None:
            organisers = {meeting.author_id}
        if not organisers:
            return
        changes = meeting_notifications.changes_for(["proposals"])
        readers = await reader_ids(session, meeting)
        await meeting_notifications.notify(session, meeting, actor, dict.fromkeys(organisers, changes), readers)

    async def for_meeting(
        self, session: AsyncSession, meeting: Meeting, status: str | None = None
    ) -> list[MeetingProposal]:
        """The proposals of *meeting* (of *status* when given), oldest first."""
        stmt = select(MeetingProposal).where(MeetingProposal.meeting_id == meeting.id)
        if status is not None:
            stmt = stmt.where(MeetingProposal.status == status)
        return list((await session.execute(stmt.order_by(MeetingProposal.id))).scalars())
