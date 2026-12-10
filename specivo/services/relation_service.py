"""RelationService — create, list, and delete issue relations."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Any, TypedDict

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.models.issue import Issue
from specivo.models.journal import RELATION_DELAY_DETAIL
from specivo.models.provenance import ORIGIN_UNKNOWN
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.schemas.relation import MAX_DELAY_DAYS
from specivo.services import acting_principal
from specivo.services.api_key_scope import is_global_admin
from specivo.services.nested_set_service import NestedSetService
from specivo.services.permission_service import Permission
from specivo.services.provenance import ConfirmationStamp, Stamp, stamp

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Relation type metadata
# ---------------------------------------------------------------------------


# Maps every user-facing type label to:
#   "sym"     — the label shown when looking at the relation from the other side
#   "reverse" — the canonical DB type to store when this is used as the "from" side
#               (None means it IS the canonical type and is stored as-is)
#   "canonical" — the DB-stored form
class RelationTypeInfo(TypedDict):
    sym: str
    reverse: str | None
    canonical: str


RELATION_TYPES: dict[str, RelationTypeInfo] = {
    "relates": {"sym": "relates", "reverse": None, "canonical": "relates"},
    "duplicates": {"sym": "duplicated", "reverse": None, "canonical": "duplicates"},
    "duplicated": {"sym": "duplicates", "reverse": "duplicates", "canonical": "duplicates"},
    "blocks": {"sym": "blocked", "reverse": None, "canonical": "blocks"},
    "blocked": {"sym": "blocks", "reverse": "blocks", "canonical": "blocks"},
    "precedes": {"sym": "follows", "reverse": None, "canonical": "precedes"},
    "follows": {"sym": "precedes", "reverse": "precedes", "canonical": "precedes"},
    "copied_to": {"sym": "copied_from", "reverse": None, "canonical": "copied_to"},
    "copied_from": {"sym": "copied_to", "reverse": "copied_to", "canonical": "copied_to"},
}

# Canonical types that support circular-dependency checking
_CIRCULAR_CHECK_TYPES = frozenset({"blocks", "precedes"})

_nested_set = NestedSetService()


def _item(issue_id: int) -> acting_principal.Item:
    return ("issue", issue_id)


async def _lock_pair(session: AsyncSession, relation_type: str, first_id: int, second_id: int) -> None:
    """Lock both issues of a ``precedes`` relation ``FOR UPDATE``, in id order (other types: nothing).

    The scheduling apply locks every issue of its graph in id order and plans
    from the relations it reads; creating, deleting or re-timing a relation
    takes its two issues the same way first, so it and an apply over them run
    one after the other (the later one sees the other's result: an apply then
    answers ``plan_changed``), never interleaved. A new relation's own cascade
    takes the rest of its graph without waiting (``held``), so it cannot
    deadlock with an apply either: it answers ``plan_changed`` instead.
    """
    if relation_type != "precedes":
        return
    await session.execute(
        select(Issue.id).where(Issue.id.in_((first_id, second_id))).order_by(Issue.id).with_for_update()
    )


def _check_delay(delay: int | None) -> None:
    """Refuse a delay past ``MAX_DELAY_DAYS`` either way (422): the dates it implies must stay in the calendar."""
    if delay is not None and abs(delay) > MAX_DELAY_DAYS:
        raise ValidationError(
            message=f"The delay must be between -{MAX_DELAY_DAYS} and {MAX_DELAY_DAYS} days.", field="delay"
        )


def _days(delay: int | None) -> str | None:
    return None if delay is None else str(delay)


@dataclass(frozen=True, slots=True)
class RemovedRelation:
    """A deleted relation: both issues and the canonical (stored) relation type."""

    issue_from: Issue
    issue_to: Issue
    relation_type: str


class RelationService:
    """Service layer for issue relation operations."""

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    async def create(
        self,
        session: AsyncSession,
        issue_from: Issue,
        issue_to: Issue,
        relation_type: str,
        delay: int | None = None,
        *,
        actor: User | None = None,
        provenance: Stamp | None = None,
        confirmed: ConfirmationStamp | None = None,
    ) -> IssueRelation:
        """Create an issue relation with normalisation and validation.

        With *actor* (a person or an agent linking the issues, over REST or
        MCP alike) the change is recorded in both issues' history; imports
        pass none, since their history comes from the source.

        Provenance: *provenance* when given (an import passes origin
        ``import``, an accepted suggestion ``similarity`` with *confirmed*),
        else the act of *actor* (``agent`` through the actor's key, ``person``
        when the actor is signed in for the request, else ``unknown``; see
        ``provenance.stamp``), else ``unknown``. A service account acting for
        a person is refused what that person could not do
        (``acting_principal.require``).

        Steps:
        1. Normalise reverse types → canonical form, swapping from/to if needed.
        2. For ``relates``: ensure lower ID is always ``issue_from_id``.
        3. Validate: not same issue, no parent-descendant relationship.
        4. Check for duplicate relation.
        5. Check circular dependency for ``blocks`` and ``precedes``.
        6. Persist.
        7. With *actor*, for ``precedes``: move the successors the relation
           now requires through the scheduling cascade (start **and** due, in
           ``push`` mode; nothing moves unless the actor may move all of it,
           and a cycle through parents and children refuses the relation).
           Imports (no actor) keep the dates of the source.
        """
        meta = RELATION_TYPES[relation_type]
        _check_delay(delay)

        # Step 1: normalise reverse types
        if meta["reverse"] is not None:
            # Swap from/to and use the canonical type
            issue_from, issue_to = issue_to, issue_from
            canonical_type = meta["reverse"]
        else:
            canonical_type = relation_type

        # Step 2: for 'relates', canonical order is lower ID first
        if canonical_type == "relates" and issue_from.id > issue_to.id:
            issue_from, issue_to = issue_to, issue_from

        from_id = issue_from.id
        to_id = issue_to.id

        # Step 3a: self-relation
        if from_id == to_id:
            raise ValidationError(
                message="An issue cannot be related to itself.",
                field="issue_to_key",
            )

        # Step 3b: parent-descendant check — relations between ancestors and
        #          descendants are disallowed to avoid contradictory semantics
        if await _nested_set.is_ancestor_of(session, issue_from, issue_to):
            raise ValidationError(
                message="Cannot create a relation between a parent issue and its descendant.",
                field="issue_to_key",
            )
        if await _nested_set.is_ancestor_of(session, issue_to, issue_from):
            raise ValidationError(
                message="Cannot create a relation between a parent issue and its descendant.",
                field="issue_to_key",
            )

        # Step 4: duplicate check
        existing = await session.execute(
            select(IssueRelation).where(
                IssueRelation.issue_from_id == from_id,
                IssueRelation.issue_to_id == to_id,
                IssueRelation.relation_type == canonical_type,
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise ValidationError(
                message=f"A '{canonical_type}' relation between these issues already exists.",
                field="relation_type",
            )

        # Step 5: circular dependency check for blocking / scheduling chains
        if canonical_type in _CIRCULAR_CHECK_TYPES:  # noqa: SIM102
            if await self._check_circular(session, from_id, to_id, canonical_type):
                raise ValidationError(
                    message=(f"Creating this '{canonical_type}' relation would introduce a circular dependency."),
                    field="relation_type",
                )

        await _lock_pair(session, canonical_type, from_id, to_id)

        # Step 6: persist, with who made it (and refused if an agent's person could not)
        relation = IssueRelation(
            issue_from_id=from_id,
            issue_to_id=to_id,
            relation_type=canonical_type,
            delay=delay,
            **await self._provenance(session, actor, issue_from, issue_to, provenance, confirmed),
        )
        session.add(relation)
        await session.flush()

        logger.info(
            "Created relation id=%d: %d %s %d (delay=%s)",
            relation.id,
            from_id,
            canonical_type,
            to_id,
            delay,
        )

        if actor is not None:
            await self._record_change(session, actor, issue_from, issue_to, canonical_type, added=True)
            # Step 7: a new "precedes" moves the successors it now requires (scheduling cascade, push).
            if canonical_type == "precedes":
                from specivo.services.scheduling_service import SchedulingService

                await SchedulingService().cascade_new_relation(session, actor, issue_from, held=(from_id, to_id))
        return relation

    @staticmethod
    async def _provenance(
        session: AsyncSession,
        actor: User | None,
        issue_from: Issue,
        issue_to: Issue,
        provenance: Stamp | None,
        confirmed: ConfirmationStamp | None,
    ) -> dict[str, Any]:
        """The provenance columns of a new relation.

        Refuses an agent whose person could not make it: that person needs
        ``manage_issue_relations`` in the project of each issue.
        """
        if actor is not None:
            # The person a service account works for must be able to link in the project of each
            # issue; the actor's own permission is the caller's check (the path issue's project).
            for project_id in sorted({issue_from.project_id, issue_to.project_id}):
                await acting_principal.require(
                    session,
                    actor,
                    Permission.MANAGE_ISSUE_RELATIONS,
                    project_id,
                    [_item(issue_from.id), _item(issue_to.id)],
                    check_actor=False,
                )
        if provenance is None:
            provenance = stamp(actor) if actor is not None else Stamp(origin=ORIGIN_UNKNOWN)
        return {**provenance.columns(), **(confirmed.columns() if confirmed is not None else {})}

    async def _record_change(
        self, session: AsyncSession, actor: User, issue_from: Issue, issue_to: Issue, relation_type: str, *, added: bool
    ) -> None:
        """Note the relation in both issues' history, each from its own side (``blocks`` / ``blocked``).

        *relation_type* is the stored (canonical) type, read from *issue_from*'s
        side: after a ``follows`` was stored as ``precedes`` with the issues
        swapped, *issue_from* is the predecessor and gets ``precedes``, the
        other issue ``follows``.
        """
        from specivo.services.journal_service import JournalService

        journals = JournalService()
        sym_type = RELATION_TYPES[relation_type]["sym"]
        await journals.record_relation_change(
            session, issue_from, actor, relation_type, issue_to.display_key, added=added
        )
        await journals.record_relation_change(session, issue_to, actor, sym_type, issue_from.display_key, added=added)

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    async def delete(
        self,
        session: AsyncSession,
        relation_id: int,
        user: User,
        *,
        via_issue: Issue | None = None,
    ) -> RemovedRelation:
        """Delete a relation by ID and return what was removed.

        Mirrors creation: *user* must be able to see **both** linked issues
        and hold ``manage_issue_relations`` in the project of at least one of
        them (a relation can be created from either side). Admins pass both
        checks.

        A relation whose other issue *user* cannot see is treated as if it
        did not exist, like ``list_for_issue`` leaves it out: ``NotFoundError``
        (404), so the response never discloses the hidden issue. When
        *via_issue* is given (the issue the caller named), the relation must
        be attached to it, otherwise ``NotFoundError`` as well.

        Raises ``NotFoundError`` when the relation does not exist or is not
        visible, ``PermissionDeniedError`` when both issues are visible but
        the permission is missing. A ``precedes`` relation's two issues are
        locked first (``_lock_pair``), so the delete and a scheduling apply
        over them run one after the other.
        """
        denied = "You do not have permission to delete this relation"
        relation, issue_from, issue_to = await self._load_for_change(
            session, relation_id, user, via_issue, denied=denied, lock=True
        )
        await _lock_pair(session, relation.relation_type, issue_from.id, issue_to.id)
        removed = RemovedRelation(issue_from=issue_from, issue_to=issue_to, relation_type=relation.relation_type)
        await session.delete(relation)
        await session.flush()
        logger.info("Deleted relation id=%d by user=%d", relation_id, user.id)
        await self._record_change(session, user, issue_from, issue_to, relation.relation_type, added=False)
        return removed

    async def update_delay(
        self, session: AsyncSession, relation_id: int, delay: int | None, user: User
    ) -> tuple[IssueRelation, Issue, Issue]:
        """Set the ``delay`` (days) of a ``precedes`` relation and note it in both issues' history.

        Who may: as for :meth:`delete` (both issues visible, else 404;
        ``manage_issue_relations`` in the project of either, else 403; an
        agent's person must hold it too). Any other relation type is 422.
        Nothing moves: a constraint the new delay breaks shows as a schedule
        conflict (``SchedulingService.conflicts``) until someone reschedules.
        A delay of 0 is stored as none (the two mean the same); returns the
        relation and its two issues.

        Both issues are locked (in id order, as the scheduling apply locks
        them), so a delay change and an apply over the same issues run one
        after the other.
        """
        _check_delay(delay)
        delay = delay or None
        relation, issue_from, issue_to = await self._load_for_change(
            session, relation_id, user, None, denied="You do not have permission to change this relation", lock=True
        )
        if relation.relation_type != "precedes":
            raise ValidationError(message="Only a 'precedes' relation has a delay.", field="delay")
        await _lock_pair(session, relation.relation_type, issue_from.id, issue_to.id)
        old = relation.delay
        if (old or None) == delay:
            return relation, issue_from, issue_to
        relation.delay = delay
        await session.flush()
        logger.info("Changed delay of relation id=%d from %s to %s by user=%d", relation_id, old, delay, user.id)
        from specivo.services.journal_service import JournalService

        journals = JournalService()
        for issue, other in ((issue_from, issue_to), (issue_to, issue_from)):
            await journals.record_relation_detail(
                session, issue, user, (RELATION_DELAY_DETAIL, other.display_key, _days(old), _days(delay))
            )
        return relation, issue_from, issue_to

    async def _load_for_change(
        self,
        session: AsyncSession,
        relation_id: int,
        user: User,
        via_issue: Issue | None,
        *,
        denied: str,
        lock: bool = False,
    ) -> tuple[IssueRelation, Issue, Issue]:
        """The relation *user* may change, with its two issues; 404 when hidden or missing, 403 without the right.

        *user* must see both issues and hold ``manage_issue_relations`` in the
        project of at least one of them (a relation can be made from either
        side); an agent's person must hold it there too and see both.
        """
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import check_permission

        stmt = select(IssueRelation).where(IssueRelation.id == relation_id)
        result = await session.execute(stmt.with_for_update() if lock else stmt)
        relation = result.scalar_one_or_none()
        not_found = NotFoundError(f"Relation {relation_id} not found")
        if relation is None:
            raise not_found
        if via_issue is not None and via_issue.id not in (relation.issue_from_id, relation.issue_to_id):
            raise not_found

        issue_service = IssueService()
        try:
            issue_from = await issue_service.get_by_id(session, relation.issue_from_id, user=user)
            issue_to = await issue_service.get_by_id(session, relation.issue_to_id, user=user)
        except NotFoundError:
            raise not_found from None

        allowed_in = None
        for project_id in sorted({issue_from.project_id, issue_to.project_id}):
            if await check_permission(user, project_id, Permission.MANAGE_ISSUE_RELATIONS, session):
                allowed_in = project_id
                break
        if allowed_in is None:
            raise PermissionDeniedError(denied)
        await acting_principal.require(
            session,
            user,
            Permission.MANAGE_ISSUE_RELATIONS,
            allowed_in,
            [_item(issue_from.id), _item(issue_to.id)],
        )
        return relation, issue_from, issue_to

    # ------------------------------------------------------------------
    # List
    # ------------------------------------------------------------------

    async def list_for_issue(self, session: AsyncSession, issue: Issue, user: User) -> list[dict]:
        """Return the relations of *issue* whose other issue *user* may see, labelled from *issue*'s side.

        The caller has already checked that *user* may see *issue*. A
        relation to an issue *user* cannot see is left out entirely, so its
        key is never disclosed.

        For each relation the ``relation_type`` field reflects the label
        appropriate for the queried issue:
        - If this issue is ``issue_from``, the stored canonical type is used.
        - If this issue is ``issue_to``, the symmetric (reverse) label is used.

        The returned dicts conform to the ``RelationOut`` schema.
        """
        # The relations with the other issue's key, in one query: joined to
        # the issue at the other end, which also applies its visibility.
        other_id = case(
            (IssueRelation.issue_from_id == issue.id, IssueRelation.issue_to_id),
            else_=IssueRelation.issue_from_id,
        )
        stmt = (
            select(IssueRelation, Issue.project_key, Issue.sequence_number)
            .join(Issue, Issue.id == other_id)
            .where(or_(IssueRelation.issue_from_id == issue.id, IssueRelation.issue_to_id == issue.id))
            .order_by(IssueRelation.id)
        )
        if not is_global_admin(user):
            from specivo.services.issue_service import IssueService

            visibility = await IssueService().visible_issues_clause(session, user)
            if visibility is not None:
                stmt = stmt.where(visibility)
        relations: list[IssueRelation] = []
        key_map: dict[int, str] = {issue.id: issue.display_key}
        for relation, project_key, sequence_number in (await session.execute(stmt)).all():
            relations.append(relation)
            other = relation.issue_to_id if relation.issue_from_id == issue.id else relation.issue_from_id
            key_map[other] = f"{project_key}-{sequence_number}"

        out: list[dict] = []
        for r in relations:
            if r.issue_from_id == issue.id:
                # Issue is the "from" side — use canonical type as-is
                shown_type = r.relation_type
                from_key = key_map.get(r.issue_from_id, str(r.issue_from_id))
                to_key = key_map.get(r.issue_to_id, str(r.issue_to_id))
            else:
                # Issue is the "to" side — use the symmetric (reverse) label
                shown_type = RELATION_TYPES[r.relation_type]["sym"]
                # Swap keys so from_key is always the queried issue
                from_key = key_map.get(r.issue_to_id, str(r.issue_to_id))
                to_key = key_map.get(r.issue_from_id, str(r.issue_from_id))

            out.append(
                {
                    "id": r.id,
                    "issue_from_key": from_key,
                    "issue_to_key": to_key,
                    "relation_type": shown_type,
                    "delay": r.delay,
                }
            )

        return out

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _check_circular(
        self,
        session: AsyncSession,
        from_id: int,
        to_id: int,
        relation_type: str,
    ) -> bool:
        """BFS traversal to detect circular dependencies.

        For ``blocks``:  checks whether ``to_id`` eventually blocks ``from_id``.
        For ``precedes``: checks whether ``to_id`` eventually precedes ``from_id``.

        Returns True if adding (from_id → to_id) would create a cycle.
        """
        visited: set[int] = set()
        queue: deque[int] = deque([to_id])

        while queue:
            current = queue.popleft()
            if current == from_id:
                return True
            if current in visited:
                continue
            visited.add(current)

            # Find all nodes that current points TO via the same relation type
            result = await session.execute(
                select(IssueRelation.issue_to_id).where(
                    IssueRelation.issue_from_id == current,
                    IssueRelation.relation_type == relation_type,
                )
            )
            for (next_id,) in result.all():
                if next_id not in visited:
                    queue.append(next_id)

        return False
