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

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import gettext as _
from specivo.models.entity_link import KIND_TYPED_LINK, TYPED_LINK_TYPES, EntityLink
from specivo.models.issue import Issue
from specivo.models.link_suggestion import (
    ITEM_ISSUE,
    ITEM_TYPES,
    ITEM_WIKI_PAGE,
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
from specivo.services.link_suggestion_service import (
    OP_ACCEPT,
    OP_DISMISS,
    OPS,
    Item,
    _item_info,
    default_model_id,
)
from specivo.services.permission_service import Permission
from specivo.services.provenance import ConfirmationStamp, Stamp, confirmation_stamp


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

    project_id, _ref = await _item_info(session, (root[0], int(root[1])))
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


async def _require_visible(session: AsyncSession, user: User, items: Iterable[Item]) -> None:
    """Refuse (not found) an item *user* may not see, or that does not exist (or is in the trash), alike.

    Callers resolve refs first; this is the backstop.
    """
    from specivo.core.exceptions import NotFoundError
    from specivo.services.entity_link_service import _Reader

    reader = _Reader(session, user)
    wanted = list(items)
    await reader.load(wanted)
    if not all(reader.visible(item) for item in wanted):
        raise NotFoundError("Item not found")


def check_link_type(source: Item, target: Item, link_type: str | None) -> str:
    """The link type an accept uses: a relation type for two issues, else a typed link type."""
    from specivo.core.exceptions import ValidationError
    from specivo.services.relation_service import RELATION_TYPES

    if source[0] == ITEM_ISSUE and target[0] == ITEM_ISSUE:
        value = link_type or "relates"
        if value not in RELATION_TYPES:
            raise ValidationError(
                f"Two issues are linked by a relation: link_type must be one of {', '.join(RELATION_TYPES)}",
                field="link_type",
            )
        return value
    value = link_type or "see_also"
    if value not in TYPED_LINK_TYPES:
        raise ValidationError(
            f"link_type must be one of {', '.join(TYPED_LINK_TYPES)}",
            field="link_type",
        )
    return value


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
    """
    from specivo.core.exceptions import NotFoundError, ValidationError

    if op not in OPS:
        raise ValidationError(f"op must be one of {', '.join(OPS)}", field="op")
    if source == target:
        raise ValidationError(_("An item cannot be linked to itself"), field="other_ref")
    if source[0] not in ITEM_TYPES or target[0] not in ITEM_TYPES:
        raise ValidationError(_("Suggested links join issues and wiki pages only"), field="other_ref")
    value = check_link_type(source, target, link_type) if op == OP_ACCEPT else ""

    # Visibility first: a missing item and a hidden one are refused with the same error.
    await _require_visible(session, user, [source, target])
    source_project_id, source_ref = await _item_info(session, source)
    target_project_id, target_ref = await _item_info(session, target)
    await _require_decide_permission(session, user, source, target, source_project_id, target_project_id)

    model_id = await default_model_id(session)
    first, second = pair_key(source, target)
    row = None
    if model_id is not None:
        row = (
            await session.execute(
                select(EntitySuggestion)
                .where(
                    EntitySuggestion.model_id == model_id,
                    EntitySuggestion.source_issue_id == (first[1] if first[0] == ITEM_ISSUE else None),
                    EntitySuggestion.source_wiki_page_id == (first[1] if first[0] == ITEM_WIKI_PAGE else None),
                    EntitySuggestion.target_issue_id == (second[1] if second[0] == ITEM_ISSUE else None),
                    EntitySuggestion.target_wiki_page_id == (second[1] if second[0] == ITEM_WIKI_PAGE else None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
    if row is None or row.status != STATUS_SUGGESTED:
        if row is not None:
            if row.status == STATUS_ACCEPTED:
                message = _("The suggested link between %(source)s and %(target)s was already accepted")
            else:
                message = _("The suggested link between %(source)s and %(target)s was already dismissed")
            raise ValidationError(message % {"source": source_ref, "target": target_ref})
        raise NotFoundError(
            _("No suggested link between %(source)s and %(target)s") % {"source": source_ref, "target": target_ref}
        )

    decision = Decision(op=op, status="", source_ref=source_ref, target_ref=target_ref, project_id=source_project_id)
    confirmed = confirmation_stamp(user)
    if op == OP_ACCEPT:
        decision.link_type = value
        await _accept(session, user, decision, row, (source, target), source_project_id, confirmed)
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


async def _accept(
    session: AsyncSession,
    user: User,
    decision: Decision,
    row: EntitySuggestion,
    pair: tuple[Item, Item],
    source_project_id: int,
    confirmed: ConfirmationStamp,
) -> None:
    """Make the link an accepted suggestion stands for: origin ``similarity``, confirmed by *user*."""
    from specivo.core.exceptions import NotFoundError

    source, target = pair
    link_type = str(decision.link_type)
    model_name = await session.scalar(select(EmbeddingModel.model_name).where(EmbeddingModel.id == row.model_id))
    provenance = Stamp(origin=ORIGIN_SIMILARITY, origin_detail=(model_name or "")[:64] or None)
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
        link = await _add_typed_link(session, source, target, source_project_id, link_type, decision.target_ref)
        for name, value in {**provenance.columns(), **confirmed.columns()}.items():
            setattr(link, name, value)
        decision.link_kind = KIND_TYPED_LINK


async def _add_typed_link(
    session: AsyncSession, source: Item, target: Item, source_project_id: int, link_type: str, target_ref: str
) -> EntityLink:
    from specivo.core.exceptions import ValidationError
    from specivo.services.entity_link_service import _lock_projects

    target_project_id, _target_ref = await _item_info(session, target)
    await _lock_projects(session, [source_project_id, target_project_id])
    # One typed link per pair, whichever way it points.
    ends = [
        and_(_source_column(source) == source[1], _target_column(target) == target[1]),
        and_(_source_column(target) == target[1], _target_column(source) == source[1]),
    ]
    existing = await session.scalar(
        select(EntityLink.id).where(EntityLink.kind == KIND_TYPED_LINK, or_(*ends)).limit(1)
    )
    if existing is not None:
        raise ValidationError(_("A typed link between these items already exists"), field="other_ref")
    stored_ref = target_ref.split("/", 1)[1] if target[0] == ITEM_WIKI_PAGE else target_ref
    link = EntityLink(
        source_type=source[0],
        source_issue_id=source[1] if source[0] == ITEM_ISSUE else None,
        source_wiki_page_id=source[1] if source[0] == ITEM_WIKI_PAGE else None,
        source_project_id=source_project_id,
        kind=KIND_TYPED_LINK,
        target_type=target[0],
        target_issue_id=target[1] if target[0] == ITEM_ISSUE else None,
        target_wiki_page_id=target[1] if target[0] == ITEM_WIKI_PAGE else None,
        target_project_id=target_project_id,
        target_ref=stored_ref[:255],
        link_type=link_type,
    )
    session.add(link)
    await session.flush()
    return link


def _source_column(item: Item) -> Any:
    return EntityLink.source_issue_id if item[0] == ITEM_ISSUE else EntityLink.source_wiki_page_id


def _target_column(item: Item) -> Any:
    return EntityLink.target_issue_id if item[0] == ITEM_ISSUE else EntityLink.target_wiki_page_id
