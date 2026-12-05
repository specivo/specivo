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
   needs. ``manage_issue_relations`` in the project of either issue for a
   relation; ``edit_issues`` (source issue or a comment on it) or
   ``manage_wiki`` (source wiki page) for a stored link or a concept mention.
   A service account working for a person is refused what that person could
   not do (``acting_principal.require``: 403 ``on_behalf_of_not_permitted``,
   audited without naming an item); an administrator agent working for a
   person who is not one has no admin shortcut (``admin_held_back``).
3. **Confirmable**, else 422 ``not_confirmable``: an explicit link (a
   person's, an agent's, a text link, an import, an unknown row) needs no
   confirmation; only a concept mention keeps a rejected state, so only a
   mention can be rejected.
4. **Agent**: a confirm through an API key (REST or MCP) needs the project
   setting ``ai_agent_confirm``, else 403 ``agent_confirm_not_allowed``, and
   gives ``agent_confirmed``, also when the agent acts for a person; only a
   person in a signed-in session gives ``confirmed``.

Confirming is idempotent: an edge already confirmed as strongly is left as it
is (same ``confirmed_at``); a person's confirm raises an agent's to
``confirmed``. Rejecting keeps the row, with ``rejected_at``, so the next
extraction run does not bring the mention back; it clears the confirmation,
and confirming a rejected mention clears the rejection. A change is audited
(``link_confirmed``, ``link_rejected``); a no-op is not.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.concept import ConceptMention
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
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
    grant = await _require_grant(session, actor, found)
    row = found.row
    state = _state(row)
    _require_reviewable(op, parsed[0], state)
    if op == OP_CONFIRM:
        await _require_agent_allowed(session, actor, grant[1])
        changed = _confirm(row, actor, state)
    else:
        changed = _reject(row, state)
    edge_id = f"{parsed[0]}:{parsed[1]}"
    if changed:
        await session.flush()
        await _audit(session, actor, op, edge_id, grant[1], _state(row))
    return Review(op=op, edge=edge_id, row=row, project_id=grant[1], changed=changed)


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
    row = (await session.execute(select(model).where(model.id == row_id).with_for_update())).scalar_one_or_none()
    found = None if row is None else await _FINDERS[prefix](session, row)
    if found is None:
        raise _not_found()
    reader = _Reader(session, actor)
    if prefix == EDGE_PREFIX_MENTION:
        # A concept is visible through the sources that mention it; this one is the source.
        await reader.load([found.source])
        visible = reader.visible(found.source)
    else:
        visible = bool(await reader.filter([found.raw]))
    if not visible:
        raise _not_found()
    return found


async def _find_link(session: AsyncSession, link: EntityLink) -> _Found | None:
    from specivo.services.entity_link_service import EntityLinkService

    source = await _link_source(session, link)
    if source is None:
        return None
    edges = await EntityLinkService()._text_edges_out(session, source, frozenset({link.kind}))
    raw = next((e for e in edges if e.identity == ("text", link.id)), None)
    if raw is None:
        return None
    permission = Permission.EDIT_ISSUES if source[0] == "issue" else Permission.MANAGE_WIKI
    project_id = await _project_of(session, source)
    return None if project_id is None else _Found(link, raw, source, [(permission, project_id)])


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
    projects = (
        await session.execute(
            select(Issue.project_id).where(Issue.id.in_([relation.issue_from_id, relation.issue_to_id]))
        )
    ).scalars()
    grants = [(Permission.MANAGE_ISSUE_RELATIONS, project_id) for project_id in sorted(set(projects))]
    return _Found(relation, raw, source, grants)


async def _find_mention(session: AsyncSession, mention: ConceptMention) -> _Found | None:
    from specivo.services.entity_link_concepts import item_concept_edges

    source: NodeKey = mention.source
    edges = await item_concept_edges(session, source, rejected=True)
    raw = next((e for e in edges if e.identity == ("mentions", mention.id)), None)
    if raw is None:
        return None
    permission = Permission.EDIT_ISSUES if source[0] == "issue" else Permission.MANAGE_WIKI
    project_id = await _project_of(session, source)
    return None if project_id is None else _Found(mention, raw, source, [(permission, project_id)])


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


async def _require_grant(session: AsyncSession, actor: User, found: _Found) -> Grant:
    """The grant *actor* confirms with: one it holds and, for an agent working for a person, that person too.

    Refuses with 403 ``permission_denied`` when *actor* holds none, and
    through ``acting_principal.require`` (audited) when the person holds none
    of those *actor* holds.
    """
    ends = (found.raw.source, found.raw.target)
    items = [end for end in ends if end is not None and end[0] in ("issue", "wiki_page")]
    held = [grant for grant in found.grants if await check_permission(actor, grant[1], grant[0], session)]
    if not held:
        raise PermissionDeniedError("You do not have permission to confirm or reject this link")
    for permission, project_id in held:
        if await acting_principal.person_refusal(session, actor, permission, project_id, items) is None:
            return permission, project_id
    permission, project_id = held[0]
    await acting_principal.require(session, actor, permission, project_id, items, check_actor=False)
    return permission, project_id  # pragma: no cover - require refused above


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


async def _require_agent_allowed(session: AsyncSession, actor: User, project_id: int) -> None:
    principal = acting_principal.principal_for(actor.id)
    if principal is None or principal.api_key_id is None:
        return
    settings = await session.scalar(select(Project.settings).where(Project.id == project_id))
    if not agent_confirm_allowed(settings):
        raise AppError(
            code=CODE_AGENT_CONFIRM_NOT_ALLOWED,
            message="This project does not let agents confirm links; a person confirms them in the browser",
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
    if getattr(row, "rejected_at", None) is not None:
        row.rejected_at = None
    return True


def _reject(row: Any, state: str) -> bool:
    if state == CONFIRMATION_REJECTED:
        return False
    row.rejected_at = utcnow()
    row.confirmed_by_id = None
    row.confirmed_via_api_key_id = None
    row.confirmed_on_behalf_of_id = None
    row.confirmed_at = None
    row.confirmed_channel_unknown = False
    return True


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
        resource_type="link",
        resource_id=int(edge.split(":", 1)[1]),
        project_id=project_id,
        details=details,
    )


async def can_review_mentions(session: AsyncSession, user: User, item: NodeKey) -> bool:
    """Whether *user* may confirm or reject the concept mentions of the issue or page *item* (for the buttons).

    The permission :func:`review` asks for a mention: ``edit_issues`` on an
    issue, ``manage_wiki`` on a page, in the item's project. Never for the
    anonymous user.
    """
    if user.is_anonymous or item[0] not in ("issue", "wiki_page"):
        return False
    project_id = await _project_of(session, item)
    if project_id is None:
        return False
    permission = Permission.EDIT_ISSUES if item[0] == "issue" else Permission.MANAGE_WIKI
    return await check_permission(user, project_id, permission, session)
