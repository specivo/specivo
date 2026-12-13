"""Confirming or rejecting a stored link that a rule or a model made (``POST /api/v1/links/confirm/``, ``/reject/``).

An edge is named by its id (``link:12``, ``relation:7``, ``mention:31``, see
``link_provenance``). :func:`review` runs the checks in this order:

1. **Found and visible**, else 404 ``not_found``. The edge is read the way
   the graph reads it (``entity_link_service`` and ``entity_link_concepts``)
   and goes through the same reader filter, so an edge whose end, comment or
   wiki the caller may not see answers exactly like one that does not exist:
   same status, code and message. A rejected mention is still found (it can
   be confirmed again, and rejecting it twice is a no-op).
2. **Permission**, else 403 ``permission_denied``: what making the link
   needs, in **every** project the edge touches (as when a suggested link is
   accepted). ``manage_issue_relations`` in the project of each issue for a
   relation; for a stored link or a concept mention, ``edit_issues`` (source
   issue or a comment on it) or ``manage_wiki`` (source wiki page) in the
   source's project and, when the link points into another project, the
   same for its target there (``edit_issues`` for an issue, ``manage_wiki``
   for a page). Holding it on one end only is not enough. A glossary rule's
   mention also needs ``manage_glossary`` in its project. A service account
   working for a person is refused what that person could not do in any of
   those projects (``acting_principal.require``: 403
   ``on_behalf_of_not_permitted``, audited without naming an item); an
   administrator agent working for a person who is not one has no admin
   shortcut (``admin_held_back``).
3. **Confirmable**, else 422 ``not_confirmable``: an explicit link (a
   person's, an agent's, a text link, an import, an unknown row) needs no
   confirmation; only a concept mention keeps a rejected state, so only a
   mention can be rejected.
4. **Agent**: a confirm or a reject through an API key (REST or MCP) or a
   login token (``Authorization: Bearer``) needs the project setting
   ``ai_agent_confirm`` in every project the edge touches, else 403
   ``agent_confirm_not_allowed``, audited as below (a reject is a decision that lasts: the
   next extraction does not bring the mention back). A confirm through a key
   gives ``agent_confirmed``, also when the agent acts for a person; through
   a login token, ``confirmed_channel_unknown`` (who is known, the channel
   not); only a person in a browser session gives ``confirmed``.

Confirming is idempotent: an edge already confirmed as strongly is left as it
is (same ``confirmed_at``); a person's confirm raises an agent's to
``confirmed``. Rejecting keeps the row, with ``rejected_at``, so the next
extraction run does not bring the mention back; it clears the confirmation,
and confirming a rejected mention clears the rejection. A rejected mention
records who rejected it (``rejected_by_id``, ``rejected_via_api_key_id``,
``rejected_on_behalf_of_id``, as for a confirm). A change is audited
(``link_confirmed``, ``link_rejected``); a no-op is not. A refusal of the
caller's own rights (``permission_denied``, ``agent_confirm_not_allowed``)
writes ``access_denied`` with ``reason``, the edge and the key, throttled per
actor, key, reason and edge (``audit_throttle``: one row a minute, repeats
counted), held until after the response, so it survives the refusal's
rollback on every channel (REST, MCP, the web pages).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.provenance import ORIGIN_RULE
from specivo.models.relation import IssueRelation
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import acting_principal
from specivo.services.link_provenance import (
    EDGE_PREFIX_LINK,
    EDGE_PREFIX_MENTION,
    EDGE_PREFIX_RELATION,
    MODEL_OF_PREFIX,
    parse_edge_id,
)
from specivo.services.permission_service import Permission, check_permission
from specivo.services.provenance import (
    CODE_AGENT_CONFIRM_NOT_ALLOWED,
    CODE_NOT_CONFIRMABLE,
    CONFIRMATION_AGENT_CONFIRMED,
    CONFIRMATION_CHANNEL_UNKNOWN,
    CONFIRMATION_CONFIRMED,
    CONFIRMATION_EXPLICIT,
    CONFIRMATION_REJECTED,
    agent_confirm_allowed,
    confirmation,
    confirmation_stamp,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.entity_link_model import NodeKey, _RawEdge

OP_CONFIRM = "confirm"
OP_REJECT = "reject"
REVIEW_OPS = (OP_CONFIRM, OP_REJECT)

#: A permission and the project it is asked in.
Grant = tuple[Permission, int]


@dataclass(slots=True)
class Review:
    """What a confirm or reject did: the edge, its row as stored now, and whether anything changed."""

    op: str
    edge: str
    row: Any
    project_id: int
    changed: bool


@dataclass(slots=True)
class _Found:
    row: Any
    raw: _RawEdge
    # The issue or page whose text or link it is: the permission is asked there.
    source: NodeKey
    grants: list[Grant]


def _not_found() -> NotFoundError:
    """The one answer for an edge that does not exist and for one the caller may not see."""
    return NotFoundError("Link not found")


async def review(session: AsyncSession, actor: User, op: str, edge: str) -> Review:
    """Confirm or reject *edge* as *actor* (see the module docstring); flushes, does not commit."""
    if op not in REVIEW_OPS:
        raise ValidationError(f"op must be one of: {', '.join(REVIEW_OPS)}", field="op")
    parsed = parse_edge_id(edge)
    if parsed is None:
        raise ValidationError("edge is an id such as mention:31, link:12 or relation:7", field="edge")
    found = await _find_visible(session, actor, *parsed)
    edge_id = f"{parsed[0]}:{parsed[1]}"
    await _require_grants(session, actor, found, edge_id)
    await _require_person_sees(session, actor, parsed[0], found)
    project_ids = sorted({project_id for _permission, project_id in found.grants})
    row = found.row
    state = _state(row)
    _require_reviewable(op, parsed[0], state)
    await _require_agent_allowed(session, actor, project_ids, edge_id)
    changed = _confirm(row, actor, state) if op == OP_CONFIRM else _reject(row, actor, state)
    # The source's project: where the link is written.
    home = found.grants[0][1]
    if changed:
        await session.flush()
        await _audit(session, actor, op, edge_id, home, _state(row))
    return Review(op=op, edge=edge_id, row=row, project_id=home, changed=changed)


def _state(row: Any) -> str:
    return confirmation(
        row.origin,
        row.confirmed_at,
        row.confirmed_via_api_key_id,
        getattr(row, "rejected_at", None),
        channel_unknown=row.confirmed_channel_unknown,
    )


# -- 1. found and visible ----------------------------------------------------


async def _find_visible(session: AsyncSession, actor: User, prefix: str, row_id: int) -> _Found:
    """The row of the edge and its raw edge, when *actor* may see the edge; else the same 404 either way."""
    from specivo.services.entity_link_service import _Reader

    model = MODEL_OF_PREFIX[prefix]
    row = (await session.execute(select(model).where(model.id == row_id))).scalar_one_or_none()
    found = None if row is None else await _FINDERS[prefix](session, row)
    if found is None or not await _sees(_Reader(session, actor), prefix, found):
        raise _not_found()
    # Locked only once the caller may see it; read again under the lock.
    stmt = select(model).where(model.id == row_id).with_for_update().execution_options(populate_existing=True)
    found.row = (await session.execute(stmt)).scalar_one()
    if (
        prefix == EDGE_PREFIX_MENTION
        and found.row.origin == ORIGIN_RULE
        and all(permission != Permission.MANAGE_GLOSSARY for permission, _project in found.grants)
    ):
        # A rematch turned the row into a rule's mention between the two reads: it needs the glossary grant too.
        found.grants.append((Permission.MANAGE_GLOSSARY, found.grants[0][1]))
    return found


async def _sees(reader: Any, prefix: str, found: _Found) -> bool:
    """Whether *reader* sees the edge: its source for a mention (a concept shows through it), else the raw edge."""
    if prefix == EDGE_PREFIX_MENTION:
        await reader.load([found.source])
        return bool(reader.visible(found.source))
    return bool(await reader.filter([found.raw]))


async def _find_link(session: AsyncSession, link: EntityLink) -> _Found | None:
    from specivo.services.entity_link_service import EntityLinkService

    source = await _link_source(session, link)
    if source is None:
        return None
    edges = await EntityLinkService()._text_edges_out(session, source, frozenset({link.kind}), link_id=link.id)
    raw = next((e for e in edges if e.identity == ("text", link.id)), None)
    if raw is None:
        return None
    grants = await _item_grants(session, [source, raw.target])
    return None if not grants else _Found(link, raw, source, grants)


async def _item_grants(session: AsyncSession, items: list[NodeKey | None]) -> list[Grant]:
    """The edit permission of each issue or page in *items* (the source first), in its project, once per project.

    Empty when the source has no project any more. A target in the source's
    project adds nothing: the source's permission covers the link there.
    """
    grants: list[Grant] = []
    for item in items:
        if item is None or item[0] not in ("issue", "wiki_page"):
            continue
        project_id = await _project_of(session, item)
        if project_id is None:
            if not grants:
                return []
            continue
        if all(project_id != held for _permission, held in grants):
            grants.append((_edit_permission(item), project_id))
    return grants


def _edit_permission(item: NodeKey) -> Permission:
    return Permission.EDIT_ISSUES if item[0] == "issue" else Permission.MANAGE_WIKI


async def _link_source(session: AsyncSession, link: EntityLink) -> NodeKey | None:
    if link.source_issue_id is not None:
        return ("issue", link.source_issue_id)
    if link.source_wiki_page_id is not None:
        return ("wiki_page", link.source_wiki_page_id)
    row = (
        await session.execute(
            select(Journal.issue_id, Journal.wiki_page_id).where(Journal.id == link.source_journal_id)
        )
    ).first()
    if row is None:
        return None
    return ("issue", row.issue_id) if row.issue_id is not None else ("wiki_page", row.wiki_page_id)


async def _find_relation(session: AsyncSession, relation: IssueRelation) -> _Found | None:
    from specivo.services.entity_link_service import _relation_edges

    source: NodeKey = ("issue", relation.issue_from_id)
    edges = await _relation_edges(session, source)
    raw = next((e for e in edges if e.identity == ("relation", relation.id)), None)
    if raw is None:
        return None
    grants: list[Grant] = []
    for issue_id in (relation.issue_from_id, relation.issue_to_id):
        project_id = await session.scalar(select(Issue.project_id).where(Issue.id == issue_id))
        if project_id is not None and all(project_id != held for _permission, held in grants):
            grants.append((Permission.MANAGE_ISSUE_RELATIONS, project_id))
    return _Found(relation, raw, source, grants) if grants else None


async def _find_mention(session: AsyncSession, mention: ConceptMention) -> _Found | None:
    from specivo.services.entity_link_concepts import item_concept_edges

    source: NodeKey = mention.source
    edges = await item_concept_edges(session, source, rejected=True)
    raw = next((e for e in edges if e.identity == ("mentions", mention.id)), None)
    if raw is None:
        return None
    # The concept belongs to the source's project: one project.
    grants = await _item_grants(session, [source])
    if grants and mention.origin == ORIGIN_RULE:
        # A glossary rule's mention: rejecting it overrides the glossary, so it also needs ``manage_glossary``.
        grants.append((Permission.MANAGE_GLOSSARY, grants[0][1]))
    return _Found(mention, raw, source, grants) if grants else None


_FINDERS: dict[str, Callable[[AsyncSession, Any], Awaitable[_Found | None]]] = {
    EDGE_PREFIX_LINK: _find_link,
    EDGE_PREFIX_RELATION: _find_relation,
    EDGE_PREFIX_MENTION: _find_mention,
}


async def _project_of(session: AsyncSession, item: NodeKey) -> int | None:
    if item[0] == "issue":
        return await session.scalar(select(Issue.project_id).where(Issue.id == item[1]))
    return await session.scalar(
        select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == item[1])
    )


# -- 2. permission -------------------------------------------------------------


async def _require_grants(session: AsyncSession, actor: User, found: _Found, edge: str) -> None:
    """*actor* needs every grant of the edge, and so does the person an agent works for.

    403 ``permission_denied`` when *actor* lacks one (audited, :func:`_audit_refusal`);
    ``acting_principal.require`` (audited) when the person lacks one.
    """
    ends = (found.raw.source, found.raw.target)
    items = [end for end in ends if end is not None and end[0] in ("issue", "wiki_page")]
    for permission, project_id in found.grants:
        if not await _holds(session, actor, project_id, permission):
            await _audit_refusal(session, actor, "permission_denied", edge, project_id, permission)
            raise PermissionDeniedError("You do not have permission to confirm or reject this link")
    for permission, project_id in found.grants:
        await acting_principal.require(session, actor, permission, project_id, items, check_actor=False)


async def _holds(session: AsyncSession, user: User, project_id: int, permission: Permission) -> bool:
    """Whether *user* holds *permission* in the project; ``manage_glossary`` as the glossary asks it (wiki on)."""
    if permission == Permission.MANAGE_GLOSSARY:
        from specivo.services import glossary_access

        return await glossary_access.can_manage(session, user, project_id)
    return await check_permission(user, project_id, permission, session)


async def _require_person_sees(session: AsyncSession, actor: User, prefix: str, found: _Found) -> None:
    """An agent working for a person reviews only an edge that person sees, every end included.

    ``acting_principal.require`` already checked the issue and page ends;
    this covers the others (a commit, a file, a hub). Refused the same way:
    403 ``on_behalf_of_not_permitted``, audited without naming an item.
    """
    from specivo.models.user import User as UserModel
    from specivo.services.entity_link_service import _Reader

    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return
    person = await session.get(UserModel, principal.on_behalf_of_id)
    if person is None or not await _sees(_Reader(session, person), prefix, found):
        permission, project_id = found.grants[0]
        await acting_principal.refuse(
            session, actor, principal, permission, project_id, acting_principal.CODE_NOT_PERMITTED
        )


# -- 3. confirmable -------------------------------------------------------------


def _require_reviewable(op: str, prefix: str, state: str) -> None:
    if state == CONFIRMATION_EXPLICIT:
        raise AppError(
            code=CODE_NOT_CONFIRMABLE,
            message="This link was made on purpose or written in a text; it needs no confirmation",
            status_code=422,
            field="edge",
        )
    if op == OP_REJECT and prefix != EDGE_PREFIX_MENTION:
        raise AppError(
            code=CODE_NOT_CONFIRMABLE,
            message="Only a concept mention can be rejected; remove this link instead",
            status_code=422,
            field="edge",
        )


# -- 4. agent ---------------------------------------------------------------------


async def _require_agent_allowed(session: AsyncSession, actor: User, project_ids: list[int], edge: str) -> None:
    """A confirm or reject through a key or login token needs ``ai_agent_confirm`` in every project of the edge.

    Only a browser session is a person's own review (``acting_principal.through_key_or_token``).
    A refusal is audited (:func:`_audit_refusal`), naming the first project that does not allow it.
    """
    if not acting_principal.through_key_or_token(actor.id):
        return
    rows = (await session.execute(select(Project.id, Project.settings).where(Project.id.in_(project_ids)))).all()
    allowed = {project_id for project_id, value in rows if agent_confirm_allowed(value)}
    refused = [project_id for project_id in project_ids if project_id not in allowed]
    if refused:
        await _audit_refusal(session, actor, CODE_AGENT_CONFIRM_NOT_ALLOWED, edge, refused[0], None)
        raise AppError(
            code=CODE_AGENT_CONFIRM_NOT_ALLOWED,
            message="This project does not let agents confirm or reject links; a person does it in the browser",
            status_code=403,
        )


# -- the change -------------------------------------------------------------------


def _confirm(row: Any, actor: User, state: str) -> bool:
    stamp = confirmation_stamp(actor)
    by_person = stamp.confirmed_via_api_key_id is None and not stamp.confirmed_channel_unknown
    if state == CONFIRMATION_CONFIRMED:
        return False
    if state in (CONFIRMATION_AGENT_CONFIRMED, CONFIRMATION_CHANNEL_UNKNOWN) and not by_person:
        return False
    for name, value in stamp.columns().items():
        setattr(row, name, value)
    if isinstance(row, ConceptMention):
        # Only a mention keeps a rejection; confirming it again clears who rejected it.
        _set_rejection(row, None, None, None, None)
    return True


def _reject(row: ConceptMention, actor: User, state: str) -> bool:
    """Reject the mention as *actor*: who, through which key and for whom; the confirmation is cleared."""
    if state == CONFIRMATION_REJECTED:
        return False
    principal = acting_principal.principal_for(actor.id)
    key_id = principal.api_key_id if principal is not None else None
    # The person acted for, only when it is someone else (as the audit rows and the backfill record it).
    person = principal.on_behalf_of_id if principal is not None and principal.acts_for_someone_else else None
    _set_rejection(row, utcnow(), actor.id, key_id, person)
    row.confirmed_by_id = None
    row.confirmed_via_api_key_id = None
    row.confirmed_on_behalf_of_id = None
    row.confirmed_at = None
    row.confirmed_channel_unknown = False
    return True


def _set_rejection(
    row: ConceptMention, at: datetime | None, by_id: int | None, key_id: int | None, person_id: int | None
) -> None:
    row.rejected_at = at
    row.rejected_by_id = by_id
    row.rejected_via_api_key_id = key_id
    row.rejected_on_behalf_of_id = person_id


async def _audit_refusal(
    session: AsyncSession, actor: User, reason: str, edge: str, project_id: int, permission: Permission | None
) -> None:
    """Audit a refused confirm or reject as ``access_denied``, throttled per actor, key, reason and edge.

    Through ``audit_throttle`` (one row a minute per key, repeats counted), held
    on the request's audit context and written after the response, or in a
    session of its own: never in the caller's transaction, which the refusal
    rolls back. The same for REST, MCP and the web pages; a looping agent
    cannot flood the log.
    """
    from specivo.services import audit_throttle
    from specivo.services.security_audit_service import AuditEvent

    principal = acting_principal.principal_for(actor.id)
    key_id = principal.api_key_id if principal is not None else None
    details: dict[str, Any] = {"reason": reason, "edge": edge, "api_key_id": key_id}
    if principal is not None and principal.acts_for_someone_else:
        details["on_behalf_of"] = principal.on_behalf_of_id
    if permission is not None:
        details["permission"] = str(permission)
    prefix, _sep, row_id = edge.partition(":")
    await audit_throttle.write(
        session,
        f"{AuditEvent.ACCESS_DENIED}:link_review:{actor.id}:{key_id or '-'}:{reason}:{edge}",
        AuditEvent.ACCESS_DENIED,
        user_id=actor.id,
        project_id=project_id,
        permission=None if permission is None else str(permission),
        resource_type=_RESOURCE_TYPES[prefix],
        resource_id=int(row_id),
        details=details,
    )


#: The audit ``resource_type`` of each kind of edge row.
_RESOURCE_TYPES = {
    EDGE_PREFIX_LINK: "entity_link",
    EDGE_PREFIX_RELATION: "issue_relation",
    EDGE_PREFIX_MENTION: "concept_mention",
}


async def _audit(session: AsyncSession, actor: User, op: str, edge: str, project_id: int, state: str) -> None:
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    principal = acting_principal.principal_for(actor.id)
    details: dict[str, Any] = {"edge": edge, "confirmation": state}
    if principal is not None:
        details["api_key_id"] = principal.api_key_id
        if principal.acts_for_someone_else:
            details["on_behalf_of"] = principal.on_behalf_of_id
    await SecurityAuditService().log_event(
        session,
        AuditEvent.LINK_CONFIRMED if op == OP_CONFIRM else AuditEvent.LINK_REJECTED,
        user_id=actor.id,
        resource_type=_RESOURCE_TYPES[edge.split(":", 1)[0]],
        resource_id=int(edge.split(":", 1)[1]),
        project_id=project_id,
        details=details,
    )


async def mention_review_rights(
    session: AsyncSession, user: User, item: NodeKey, *, project_id: int | None = None, rules: bool = True
) -> tuple[bool, bool]:
    """Whether *user* may confirm or reject the mentions of the issue or page *item*, for the buttons.

    Returns ``(a mention, a glossary rule's mention)``: the permission
    :func:`review` asks for a mention, ``edit_issues`` on an issue or
    ``manage_wiki`` on a page in the item's project, read once for both; a
    rule's mention also needs ``manage_glossary`` there, which needs the
    project's wiki module on like every glossary write. Never for the
    anonymous user. A caller that knows the item's project passes
    *project_id*; otherwise it is read. With *rules* False (no rule's
    mention to show) ``manage_glossary`` is not read and the second is False.
    """
    if user.is_anonymous or item[0] not in ("issue", "wiki_page"):
        return False, False
    if project_id is None:
        project_id = await _project_of(session, item)
    if project_id is None:
        return False, False
    if not await check_permission(user, project_id, _edit_permission(item), session):
        return False, False
    return True, rules and await _holds(session, user, project_id, Permission.MANAGE_GLOSSARY)


async def audit_agent_confirm_setting(
    session: AsyncSession, project: Project, old: bool, actor: User | None, request: Any = None
) -> None:
    """Audit a change of the project's ``ai_agent_confirm`` (it lets agents' decisions on links count)."""
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    new = agent_confirm_allowed(project.settings)
    if new == old:
        return
    await SecurityAuditService().log_event(
        session,
        AuditEvent.PROJECT_AGENT_CONFIRM_CHANGED,
        user_id=actor.id if actor is not None else None,
        resource_type="project",
        resource_id=project.id,
        project_id=project.id,
        details={"project_key": project.key, "old": old, "new": new},
        request=request,
    )
