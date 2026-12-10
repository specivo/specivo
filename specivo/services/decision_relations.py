"""Superseding a decision by another, and linking decisions to the issues and pages that implement or document them.

**Supersede** (:func:`supersede`): decision *old* is superseded by decision
*by* of the same project. Both rows change in the caller's transaction: *old*
gets status ``superseded`` and ``superseded_by`` *by*; *by* lists *old* under
``supersedes`` (read from *old*'s column, so it can never disagree). Refused
with 422 ``supersede_self`` for a decision superseding itself and 422
``supersede_cycle`` when *by* is already, directly or down a chain, superseded
by *old*. Supersedes of one project queue on a transaction-scoped advisory
lock, so two crossing supersedes cannot build a cycle between them. Superseding
an already superseded decision again points it at the new one.

**Links** (:func:`link`, :func:`unlink`): ``implemented_by`` takes an issue,
``documented_in`` a wiki page, ``relates`` either; the target must be one the
writer may open (else 422 ``target_not_found``, the same for a missing one).
A link that exists already is 422 ``link_exists``. Unlinking a link whose
target the writer may not see is 404, as for a link that does not exist.
Both are audited as ``DECISION_UPDATED`` with ``changed: ["links"]`` and move
the decision's ``updated_at`` and ``lock_version``, as superseding moves those
of both decisions. Any decision may be named as ``by``, whatever its status
(a rejected proposal may still record what replaced an older decision).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Integer, func, literal, select
from sqlalchemy.exc import IntegrityError

from specivo.core.exceptions import AppError, ConflictError, NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.lock_namespaces import LockNamespace
from specivo.models.decision import (
    LINK_DOCUMENTED_IN,
    LINK_IMPLEMENTED_BY,
    STATUS_SUPERSEDED,
    Decision,
    DecisionLink,
)
from specivo.services import decision_access, provenance
from specivo.services.decision_items import load_view, resolve_target, target_of
from specivo.services.decision_service import CHANNEL_API, log
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

CODE_SUPERSEDE_SELF = "supersede_self"
CODE_SUPERSEDE_CYCLE = "supersede_cycle"
CODE_LINK_EXISTS = "link_exists"
CODE_LINK_TARGET_TYPE = "link_target_type"

#: The advisory lock class of superseding (with the project id as the second key).
_SUPERSEDE_LOCK = int(LockNamespace.DECISION_SUPERSEDE)
#: The longest chain walked when looking for a cycle; a chain that reaches it is refused as a cycle would be.
_CHAIN_MAX = 10_000
#: The unique index a duplicate link violates.
_UNIQUE_LINK = "uq_decision_links_decision_type_target"

#: The item types each link type takes.
_TARGETS: dict[str, frozenset[str]] = {
    LINK_IMPLEMENTED_BY: frozenset({ISSUE}),
    LINK_DOCUMENTED_IN: frozenset({WIKI_PAGE}),
}


async def supersede(
    session: AsyncSession,
    project: Project,
    old: Decision,
    by_number: int,
    actor: User,
    *,
    lock_version: int | None = None,
    channel: str = CHANNEL_API,
) -> tuple[Decision, Decision]:
    """Mark *old* superseded by decision *by_number*; ``(old, by)``. See the module docstring."""
    await decision_access.require_manage(session, actor, project)
    await session.execute(select(func.pg_advisory_xact_lock(_SUPERSEDE_LOCK, project.id)))
    by = await session.scalar(
        select(Decision)
        .where(Decision.project_id == project.id, Decision.number == by_number)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if by is None:
        raise AppError(code="not_found", message=_("Decision not found"), status_code=422, field="by")
    await session.refresh(old, with_for_update=True)
    if lock_version is not None and lock_version != old.lock_version:
        raise ConflictError(_("The decision was changed by someone else; reload it and try again"))
    if by.id == old.id:
        raise AppError(
            code=CODE_SUPERSEDE_SELF, message=_("A decision cannot supersede itself"), status_code=422, field="by"
        )
    if await _chain_reaches(session, by, old.id):
        raise AppError(
            code=CODE_SUPERSEDE_CYCLE,
            message=_("Decision %(by)s is itself superseded by this one, directly or through others")
            % {"by": by.number},
            status_code=422,
            field="by",
        )
    old.status = STATUS_SUPERSEDED
    old.superseded_by_id = by.id
    # *by* shows *old* under ``supersedes`` from now on: it changed too.
    by.updated_at = func.now()
    await session.flush()
    await session.refresh(by)
    await session.refresh(old)
    await log(session, AuditEvent.DECISION_SUPERSEDED, old, actor, channel, by=by.number)
    return old, by


async def _chain_reaches(session: AsyncSession, start: Decision, target_id: int) -> bool:
    """Whether following ``superseded_by`` from *start* reaches decision *target_id* (one recursive query)."""
    chain = (
        select(Decision.id, Decision.superseded_by_id, literal(1, Integer).label("depth"))
        .where(Decision.id == start.id)
        .cte("chain", recursive=True)
    )
    step = (
        select(Decision.id, Decision.superseded_by_id, (chain.c.depth + 1).label("depth"))
        .join(chain, Decision.id == chain.c.superseded_by_id)
        .where(chain.c.depth < _CHAIN_MAX)
    )
    chain = chain.union(step)
    found, depth = (
        await session.execute(
            select(func.count().filter(chain.c.id == target_id), func.max(chain.c.depth)).select_from(chain)
        )
    ).one()
    return bool(found) or (depth or 0) >= _CHAIN_MAX


async def link(
    session: AsyncSession,
    project: Project,
    decision: Decision,
    link_type: str,
    target_ref: str,
    actor: User,
    *,
    channel: str = CHANNEL_API,
) -> DecisionLink:
    """Link *decision* to the issue or page *target_ref* as *link_type*; see the module docstring."""
    target = await resolve_target(session, actor, target_ref)
    allowed = _TARGETS.get(link_type)
    if allowed is not None and target[0] not in allowed:
        message = (
            _("implemented_by takes an issue") if link_type == LINK_IMPLEMENTED_BY else _("documented_in takes a page")
        )
        raise AppError(code=CODE_LINK_TARGET_TYPE, message=message, status_code=422, field="target")
    await decision_access.require_manage(session, actor, project, [(target[0], int(target[1]))])
    columns = {
        "target_issue_id": target[1] if target[0] == ISSUE else None,
        "target_wiki_page_id": target[1] if target[0] == WIKI_PAGE else None,
    }
    existing = await session.scalar(
        select(DecisionLink.id).where(
            DecisionLink.decision_id == decision.id,
            DecisionLink.link_type == link_type,
            DecisionLink.target_issue_id.is_not_distinct_from(columns["target_issue_id"]),
            DecisionLink.target_wiki_page_id.is_not_distinct_from(columns["target_wiki_page_id"]),
        )
    )
    if existing is not None:
        raise _link_exists()
    row = DecisionLink(decision_id=decision.id, link_type=link_type, **columns, **provenance.stamp(actor).columns())
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError as exc:
        # The same link added by a concurrent request after the check above; any other failure is re-raised.
        if _UNIQUE_LINK not in str(exc.orig):
            raise
        raise _link_exists() from None
    await _touch(session, decision)
    await session.refresh(row)
    await log(
        session,
        AuditEvent.DECISION_UPDATED,
        decision,
        actor,
        channel,
        changed=["links"],
        link_type=link_type,
        target=f"{target[0]}:{target[1]}",
    )
    return row


async def _touch(session: AsyncSession, decision: Decision) -> None:
    """Mark *decision* changed (``updated_at``, ``lock_version``): its links are part of what it shows."""
    decision.updated_at = func.now()
    await session.flush()
    await session.refresh(decision)


def _link_exists() -> AppError:
    return AppError(code=CODE_LINK_EXISTS, message=_("This link exists already"), status_code=422, field="target")


async def unlink(
    session: AsyncSession,
    project: Project,
    decision: Decision,
    link_id: int,
    actor: User,
    *,
    channel: str = CHANNEL_API,
) -> None:
    """Remove link *link_id* of *decision*; 404 for one that is not there or whose target *actor* may not see."""
    row = await session.scalar(
        select(DecisionLink).where(DecisionLink.id == link_id, DecisionLink.decision_id == decision.id)
    )
    view = await load_view(session, actor, [], [row]) if row is not None else None
    if row is None or view is None or view.target(row) is None:
        raise NotFoundError(_("Link not found"))
    target = target_of(row)
    await decision_access.require_manage(session, actor, project, [(target[0], int(target[1]))])
    await session.delete(row)
    await _touch(session, decision)
    await log(
        session,
        AuditEvent.DECISION_UPDATED,
        decision,
        actor,
        channel,
        changed=["links"],
        link_type=row.link_type,
        target=f"{target[0]}:{target[1]}",
        removed=True,
    )


async def link_id_for(
    session: AsyncSession, decision: Decision, target_ref: str, link_type: str | None, actor: User
) -> int:
    """The id of *decision*'s link to *target_ref* (of *link_type*, when given); 404 when there is none.

    For callers that name a link by its target. Several links to one target
    (of different types) need *link_type*: 422 otherwise.
    """
    try:
        target = await resolve_target(session, actor, target_ref)
    except AppError:
        raise NotFoundError(_("Link not found")) from None
    column = DecisionLink.target_issue_id if target[0] == ISSUE else DecisionLink.target_wiki_page_id
    stmt = select(DecisionLink.id).where(DecisionLink.decision_id == decision.id, column == target[1])
    if link_type is not None:
        stmt = stmt.where(DecisionLink.link_type == link_type)
    ids = list((await session.execute(stmt)).scalars())
    if not ids:
        raise NotFoundError(_("Link not found"))
    if len(ids) > 1:
        raise AppError(
            code="validation_error",
            message=_("The decision links this item more than once: give link_type or link_id"),
            status_code=422,
            field="link_type",
        )
    return ids[0]
