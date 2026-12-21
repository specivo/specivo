"""Accepting or dismissing a suggested link, and the link an accept makes.

:func:`decide` accepts or dismisses one suggestion. Accepting two issues makes
an ``IssueRelation`` (``manage_issue_relations``, as for any relation);
accepting an issue and a page, or two pages, makes a stored ``typed_link``
from the first item to the other (``edit_issues`` on an issue,
``manage_wiki`` on a page, the permission that edits the source). Dismissing
asks for the same permission as accepting would.

The link an accept makes has origin ``similarity`` (the embedding model as
detail) and is confirmed by the decider; the suggestion row records the
decider, the key and the person an agent acted for. A service account is
refused what the person it works for could not decide
(``acting_principal.require``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import gettext as _
from specivo.models.entity_link import KIND_TYPED_LINK
from specivo.models.issue import Issue
from specivo.models.link_suggestion import (
    ITEM_ISSUE,
    ITEM_TYPES,
    ITEM_WIKI_PAGE,
    METHOD_KEYWORD,
    STATUS_ACCEPTED,
    STATUS_DISMISSED,
    STATUS_SUGGESTED,
    EntitySuggestion,
    pair_key,
)
from specivo.models.provenance import ORIGIN_SIMILARITY
from specivo.models.search import EmbeddingModel
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.audit_link_project import shared_project
from specivo.services.link_suggestion_policy import matches, methods_for_projects
from specivo.services.link_suggestion_service import (
    OP_ACCEPT,
    OP_DISMISS,
    OPS,
    Item,
    default_model_id,
    item_info,
)
from specivo.services.permission_service import Permission
from specivo.services.provenance import ConfirmationStamp, Stamp, confirmation_stamp
from specivo.services.typed_link_service import add_typed_link, check_link_type, require_visible


@dataclass(slots=True)
class Decision:
    op: str
    status: str
    source_ref: str
    target_ref: str
    link_kind: str | None = None  # "relation" or "typed_link" when accepted
    link_type: str | None = None
    relation_id: int | None = None
    project_id: int | None = None
    #: The project its audit row is filed under (``audit_link_project``): None across projects.
    audit_project_id: int | None = None

    def describe(self) -> str:
        if self.op == OP_DISMISS:
            return (
                f"Dismissed the suggested link {self.source_ref} ~ {self.target_ref}; it will not be suggested again."
            )
        if self.link_kind == "relation":
            return (
                f"Accepted: created relation #{self.relation_id}: {self.source_ref} {self.link_type} {self.target_ref}"
            )
        return f"Accepted: {self.source_ref} {self.link_type} {self.target_ref} (typed link)"


def _needed(item: Item, source: Item, target: Item) -> Permission:
    """The permission that makes a link between *source* and *target*, in the project of *item*."""
    if source[0] == ITEM_ISSUE and target[0] == ITEM_ISSUE:
        return Permission.MANAGE_ISSUE_RELATIONS
    return Permission.EDIT_ISSUES if item[0] == ITEM_ISSUE else Permission.MANAGE_WIKI


async def decide_permissions(session: AsyncSession, user: User, root: tuple[str, Any]) -> dict[str, bool]:
    """Whether *user* may accept or dismiss, from *root*, a suggestion to an issue and to a page.

    What the "Possibly related" block and the Context panel show buttons for;
    :func:`decide` checks again (cross-project items, the acting principal).
    """
    from specivo.services.permission_service import check_permission

    project_id, _ref = await item_info(session, (root[0], int(root[1])))
    if root[0] == ITEM_ISSUE:
        return {
            ITEM_ISSUE: await check_permission(user, project_id, Permission.MANAGE_ISSUE_RELATIONS, session),
            ITEM_WIKI_PAGE: await check_permission(user, project_id, Permission.EDIT_ISSUES, session),
        }
    allowed = await check_permission(user, project_id, Permission.MANAGE_WIKI, session)
    return {ITEM_ISSUE: allowed, ITEM_WIKI_PAGE: allowed}


async def _require_decide_permission(
    session: AsyncSession, user: User, source: Item, target: Item, source_project_id: int, target_project_id: int
) -> None:
    """The permission that makes the link: a relation between issues, else an edit of the source.

    When the two items are in different projects (one was moved after the
    suggestion was made), the matching permission is needed on the target's
    project too, so nobody decides for a project where they may not link.
    A service account acting for a person is refused unless that person
    holds the same permissions (``acting_principal.require``).
    """
    from specivo.core.exceptions import PermissionDeniedError
    from specivo.services.permission_service import check_permission

    checks = [(source_project_id, _needed(source, source, target))]
    if target_project_id != source_project_id:
        checks.append((target_project_id, _needed(target, source, target)))
    for project_id, permission in checks:
        if not await check_permission(user, project_id, permission, session):
            raise PermissionDeniedError(f"Permission '{permission}' denied for this project")
    # The person a service account works for needs every one of them too.
    for project_id, permission in checks:
        await acting_principal.require(session, user, permission, project_id, [source, target])


async def decide(
    session: AsyncSession,
    user: User,
    op: str,
    source: Item,
    target: Item,
    *,
    link_type: str | None = None,
) -> Decision:
    """Accept or dismiss the open suggestion between *source* and *target* (both visible to *user*).

    *source* is the item the decision is made from: an accepted typed link
    goes from it to *target*, an accepted relation reads ``source link_type
    target``, and the permission is checked in its project.

    Accepting a typed link goes through ``typed_link_service.add_typed_link``:
    a pair already linked answers 422 ``link_exists``, and open suggestions of
    the pair from other embedding models are marked accepted too.
    """
    from specivo.core.exceptions import ValidationError
    from specivo.services.entity_link_service import lock_link_projects

    if op not in OPS:
        raise ValidationError(f"op must be one of {', '.join(OPS)}", field="op")
    if source == target:
        raise ValidationError(_("An item cannot be linked to itself"), field="other_ref")
    if source[0] not in ITEM_TYPES or target[0] not in ITEM_TYPES:
        raise ValidationError(_("Suggested links join issues and wiki pages only"), field="other_ref")
    value = check_link_type(source, target, link_type) if op == OP_ACCEPT else ""

    # Visibility first: a missing item and a hidden one are refused with the same error.
    await require_visible(session, user, [source, target])
    source_project_id, source_ref = await item_info(session, source)
    target_project_id, target_ref = await item_info(session, target)
    await _require_decide_permission(session, user, source, target, source_project_id, target_project_id)
    # The link lock before the suggestion row, in the order a direct add takes them, so the two never deadlock.
    await lock_link_projects(session, [source_project_id, target_project_id])

    row = await _pending_pair(session, source, target, source_ref, target_ref)

    decision = Decision(
        op=op,
        status="",
        source_ref=source_ref,
        target_ref=target_ref,
        project_id=source_project_id,
        audit_project_id=shared_project(source_project_id, target_project_id),
    )
    confirmed = confirmation_stamp(user)
    if op == OP_ACCEPT:
        decision.link_type = value
        await _accept(session, user, decision, row, (source, target), confirmed)
        row.status = STATUS_ACCEPTED
    else:
        row.status = STATUS_DISMISSED
    row.decided_by_id = user.id
    row.decided_at = confirmed.confirmed_at
    row.decided_via_api_key_id = confirmed.confirmed_via_api_key_id
    row.decided_on_behalf_of_id = confirmed.confirmed_on_behalf_of_id
    decision.status = row.status
    await session.flush()
    return decision


async def _pending_pair(
    session: AsyncSession, source: Item, target: Item, source_ref: str, target_ref: str
) -> EntitySuggestion:
    from specivo.core.exceptions import NotFoundError, ValidationError

    model_id = await default_model_id(session)
    first, second = pair_key(source, target)
    candidates = await session.scalars(
        select(EntitySuggestion)
        .where(
            (EntitySuggestion.model_id == model_id) | (EntitySuggestion.method == METHOD_KEYWORD),
            EntitySuggestion.source_issue_id == (first[1] if first[0] == ITEM_ISSUE else None),
            EntitySuggestion.source_wiki_page_id == (first[1] if first[0] == ITEM_WIKI_PAGE else None),
            EntitySuggestion.target_issue_id == (second[1] if second[0] == ITEM_ISSUE else None),
            EntitySuggestion.target_wiki_page_id == (second[1] if second[0] == ITEM_WIKI_PAGE else None),
        )
        .order_by((EntitySuggestion.status == STATUS_SUGGESTED).desc(), EntitySuggestion.model_id.nulls_last())
        .with_for_update(of=EntitySuggestion)
    )
    rows = candidates.all()
    methods = await methods_for_projects(session, {row.project_id for row in rows}, model_id)
    row = next((candidate for candidate in rows if matches(candidate, methods.get(candidate.project_id))), None)
    refs = {"source": source_ref, "target": target_ref}
    if row is None:
        raise NotFoundError(_("No suggested link between %(source)s and %(target)s") % refs)
    if row.status == STATUS_ACCEPTED:
        raise ValidationError(_("The suggested link between %(source)s and %(target)s was already accepted") % refs)
    if row.status == STATUS_DISMISSED:
        raise ValidationError(_("The suggested link between %(source)s and %(target)s was already dismissed") % refs)
    return row


async def _accept(
    session: AsyncSession,
    user: User,
    decision: Decision,
    row: EntitySuggestion,
    pair: tuple[Item, Item],
    confirmed: ConfirmationStamp,
) -> None:
    """Make the link an accepted suggestion stands for: origin ``similarity``, confirmed by *user*."""
    from specivo.core.exceptions import NotFoundError

    source, target = pair
    link_type = str(decision.link_type)
    detail = row.method
    if detail != METHOD_KEYWORD:
        detail = await session.scalar(select(EmbeddingModel.model_name).where(EmbeddingModel.id == row.model_id)) or ""
    provenance = Stamp(origin=ORIGIN_SIMILARITY, origin_detail=detail[:64] or None)
    if source[0] == ITEM_ISSUE and target[0] == ITEM_ISSUE:
        from specivo.services.relation_service import RelationService

        issue_from = await session.get(Issue, source[1])
        issue_to = await session.get(Issue, target[1])
        if issue_from is None or issue_to is None:
            raise NotFoundError("Issue not found")
        relation = await RelationService().create(
            session, issue_from, issue_to, link_type, actor=user, provenance=provenance, confirmed=confirmed
        )
        decision.link_kind = "relation"
        decision.relation_id = relation.id
    else:
        await add_typed_link(session, user, source, target, link_type, provenance=provenance, confirmed=confirmed)
        decision.link_kind = KIND_TYPED_LINK
