"""Typed links made on purpose: adding and removing ``documents`` / ``implements`` / ... links directly.

A typed link (``entity_links.kind = 'typed_link'``) joins an issue and a wiki
page, or two pages, with one of ``TYPED_LINK_TYPES``. Two issues never get
one: they are linked by a relation (``RelationService``). There is at most one
typed link per pair, whichever way it points.

:func:`add_typed_link` runs the checks in this order:

1. **Shape**, else 422 ``validation_error``: both ends are issues or wiki
   pages and not the same item; two issues answer with a pointer to
   relations; an unknown ``link_type`` lists the allowed values.
2. **Visible**, else 404 ``not_found``: both ends exist and the actor may see
   them. A missing end and a hidden one get the same answer, which never
   names the item.
3. **Permission**, else 403 ``permission_denied``: ``edit_issues`` on an issue
   source, ``manage_wiki`` on a page source, in the source's project. A
   service account working for a person is refused what that person could
   not do (``acting_principal.require``: 403 ``on_behalf_of_not_permitted``,
   audited without naming an item).
4. **Not linked yet**, else 422 ``link_exists`` (:class:`LinkExistsError`).
   The check runs under the link lock of both projects, so two concurrent
   adds of the same pair store one row.

The new row's provenance comes from ``provenance.stamp``: ``person`` for a
signed-in person, ``agent`` through an API key (with the key, the agent
session and the person acted for). Accepting a suggestion
(``link_suggestion_decisions.decide``) passes its own stamp (origin
``similarity``) and confirmation. A pending suggestion for the same pair is
marked accepted, so it is not offered again, also after the link is removed.

:func:`remove_typed_link` deletes one typed link by id: 404 when it does not
exist or an end is hidden, 403 without the permission that adds it (on its
source). Audit rows (``TYPED_LINK_ADDED``, ``TYPED_LINK_REMOVED``) are written
by the entry points, which know the channel; :func:`audit_details` gives
their shared details.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, or_, select

from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.models.entity_link import KIND_TYPED_LINK, TYPED_LINK_TYPES, EntityLink
from specivo.models.link_suggestion import (
    ITEM_ISSUE,
    ITEM_TYPES,
    ITEM_WIKI_PAGE,
    STATUS_ACCEPTED,
    STATUS_SUGGESTED,
    EntitySuggestion,
    pair_key,
)
from specivo.services import acting_principal
from specivo.services.permission_service import Permission
from specivo.services.provenance import ConfirmationStamp, Stamp, stamp

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.user import User

Item = tuple[str, int]

#: The error code of adding a typed link that already exists (either way round).
CODE_LINK_EXISTS = "link_exists"
#: The edge id prefix of a stored link (``link:12``), as graph reads print it.
EDGE_PREFIX = "link:"


class LinkExistsError(AppError):
    """422: the two items are already joined by a typed link."""

    def __init__(self, link_id: int, link_type: str | None = None) -> None:
        super().__init__(
            code=CODE_LINK_EXISTS,
            message=_("A typed link between these items already exists"),
            status_code=422,
            field="target",
            details={"edge": f"{EDGE_PREFIX}{link_id}"},
        )
        self.link_id = link_id
        self.link_type = link_type


@dataclass(slots=True)
class TypedLink:
    """One typed link as an add or remove saw it: the row, both ends and their refs."""

    link: EntityLink
    source: Item
    target: Item
    source_ref: str
    target_ref: str
    project_id: int
    target_project_id: int

    @property
    def audit_project_id(self) -> int | None:
        """The project its audit rows are filed under (``audit_link_project``): None across projects."""
        from specivo.services.audit_link_project import shared_project

        return shared_project(self.project_id, self.target_project_id)

    @property
    def edge(self) -> str:
        return f"{EDGE_PREFIX}{self.link.id}"

    @property
    def link_type(self) -> str:
        return str(self.link.link_type)


def audit_details(found: TypedLink) -> dict[str, Any]:
    """The details of a ``TYPED_LINK_ADDED`` / ``TYPED_LINK_REMOVED`` row (the channel is added by the caller)."""
    details: dict[str, Any] = {
        "edge": found.edge,
        "ref": found.source_ref,
        "other_ref": found.target_ref,
        "link_type": found.link_type,
    }
    principal = acting_principal.current()
    if principal is not None:
        details["api_key_id"] = principal.api_key_id
        if principal.acts_for_someone_else:
            details["on_behalf_of"] = principal.on_behalf_of_id
    return details


# -- 1. shape -------------------------------------------------------------------


def check_link_type(source: Item, target: Item, link_type: str | None) -> str:
    """The link type accepting a suggestion uses: a relation type for two issues, else a typed link type."""
    from specivo.services.relation_service import RELATION_TYPES

    if source[0] == ITEM_ISSUE and target[0] == ITEM_ISSUE:
        value = link_type or "relates"
        if value not in RELATION_TYPES:
            raise ValidationError(
                f"Two issues are linked by a relation: link_type must be one of {', '.join(RELATION_TYPES)}",
                field="link_type",
            )
        return value
    return typed_link_type(link_type or "see_also")


def typed_link_type(link_type: str | None) -> str:
    """*link_type* when it is a typed link type; else 422 listing the allowed values."""
    if link_type not in TYPED_LINK_TYPES:
        raise ValidationError(
            f"link_type must be one of {', '.join(TYPED_LINK_TYPES)}",
            field="link_type",
        )
    return link_type


def _require_pair(source: Item, target: Item) -> None:
    if source[0] not in ITEM_TYPES or target[0] not in ITEM_TYPES:
        raise ValidationError(_("Typed links join issues and wiki pages only"), field="target")
    if source == target:
        raise ValidationError(_("An item cannot be linked to itself"), field="target")
    if source[0] == ITEM_ISSUE and target[0] == ITEM_ISSUE:
        raise ValidationError(
            _(
                "Two issues are linked by a relation, not a typed link: add one with "
                "POST /api/v1/issues/{key}/relations/ or specivo_add_relation"
            ),
            field="target",
        )


# -- 2. visible -------------------------------------------------------------------


def not_found() -> NotFoundError:
    """The one answer for an end that does not exist and for one the caller may not see; it names nothing."""
    return NotFoundError(_("Link target not found"))


async def require_visible(session: AsyncSession, user: User, items: Iterable[Item]) -> None:
    """Refuse (not found) an item *user* may not see, or that does not exist (or is in the trash), alike."""
    from specivo.services.entity_link_reader import GraphReader

    reader = GraphReader(session, user)
    wanted = list(items)
    await reader.load(wanted)
    if not all(reader.visible(item) for item in wanted):
        raise not_found()


async def _ends(session: AsyncSession, source: Item, target: Item) -> tuple[int, str, int, str]:
    """``(source project, source ref, target project, target ref)``; checks no visibility."""
    from specivo.services.link_suggestion_service import item_info

    try:
        source_project_id, source_ref = await item_info(session, source)
        target_project_id, target_ref = await item_info(session, target)
    except NotFoundError:
        raise not_found() from None
    return source_project_id, source_ref, target_project_id, target_ref


# -- 3. permission ------------------------------------------------------------------


def edit_permission(item: Item) -> Permission:
    """What adding or removing a typed link from *item* needs: ``edit_issues`` or ``manage_wiki``."""
    return Permission.EDIT_ISSUES if item[0] == ITEM_ISSUE else Permission.MANAGE_WIKI


async def require_permission(session: AsyncSession, actor: User, source: Item, target: Item, project_id: int) -> None:
    """The source's edit permission, for *actor* and for the person an agent works for."""
    from specivo.services.permission_service import check_permission

    permission = edit_permission(source)
    if not await check_permission(actor, project_id, permission, session):
        raise PermissionDeniedError(_("You do not have permission to link from this item"))
    await acting_principal.require(session, actor, permission, project_id, [source, target])


def _project_query(kind: str, ids: set[int]) -> Select[int, Project]:
    """``(item id, Project)`` of the issues or wiki pages *ids*."""
    from specivo.models.issue import Issue
    from specivo.models.project import Project
    from specivo.models.wiki import Wiki, WikiPage

    if kind == ITEM_ISSUE:
        return select(Issue.id, Project).join(Project, Project.id == Issue.project_id).where(id_in(Issue.id, ids))
    return (
        select(WikiPage.id, Project)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .join(Project, Project.id == Wiki.project_id)
        .where(id_in(WikiPage.id, ids))
    )


class ItemProjects:
    """The projects of issues and wiki pages, read in one query per item type and held for one request.

    Permissions for the Links block are checked in batches across these projects.
    A missing item has no project.
    """

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._projects: dict[Item, Project | None] = {}

    async def load(self, items: Iterable[Item]) -> None:
        """Read the projects of those *items* not read yet."""
        wanted = {(str(kind), int(item_id)) for kind, item_id in items} - self._projects.keys()
        found: dict[Item, Project] = {}
        for kind in (ITEM_ISSUE, ITEM_WIKI_PAGE):
            ids = {item_id for item_kind, item_id in wanted if item_kind == kind}
            if ids:
                rows = await self.session.execute(_project_query(kind, ids))
                found.update({(kind, item_id): project for item_id, project in rows})
        for item in wanted:
            self._projects[item] = found.get(item)

    async def project_id(self, item: Item) -> int | None:
        """The id of *item*'s project, or None when the item does not exist."""
        await self.load([item])
        project = self._projects[(str(item[0]), int(item[1]))]
        return None if project is None else project.id

    async def linkable_sources(self, user: User, items: Iterable[Item]) -> set[Item]:
        """Items whose source project grants the link edit permission to *user*."""
        from specivo.services.permission_service import projects_granting

        if user.is_anonymous:
            return set()
        keys = {(str(kind), int(item_id)) for kind, item_id in items}
        await self.load(keys)
        by_permission: dict[Permission, dict[Item, Project]] = {}
        for item in keys:
            if (project := self._projects[item]) is not None:
                by_permission.setdefault(edit_permission(item), {})[item] = project
        editable: set[Item] = set()
        for permission, candidates in by_permission.items():
            granted = await projects_granting(self.session, user, set(candidates.values()), permission)
            editable.update(item for item, project in candidates.items() if project.id in granted)
        return editable


# -- 4. the row ---------------------------------------------------------------------


def _source_column(item: Item) -> Any:
    return EntityLink.source_issue_id if item[0] == ITEM_ISSUE else EntityLink.source_wiki_page_id


def _target_column(item: Item) -> Any:
    return EntityLink.target_issue_id if item[0] == ITEM_ISSUE else EntityLink.target_wiki_page_id


async def find_between(session: AsyncSession, a: Item, b: Item) -> EntityLink | None:
    """The typed link between *a* and *b*, whichever way it points, or None."""
    ends = [
        and_(_source_column(a) == a[1], _target_column(b) == b[1]),
        and_(_source_column(b) == b[1], _target_column(a) == a[1]),
    ]
    stmt = select(EntityLink).where(EntityLink.kind == KIND_TYPED_LINK, or_(*ends)).order_by(EntityLink.id).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _insert(
    session: AsyncSession, ends: tuple[Item, Item], projects: tuple[int, int], target_ref: str, link_type: str
) -> EntityLink:
    from specivo.services.entity_link_service import lock_link_projects

    source, target = ends
    source_project_id, target_project_id = projects
    # Both projects' link locks: a concurrent add of the same pair waits here and then sees this row.
    await lock_link_projects(session, [source_project_id, target_project_id])
    existing = await find_between(session, source, target)
    if existing is not None:
        raise LinkExistsError(existing.id, existing.link_type)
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
    return link


async def _accept_pending(
    session: AsyncSession, actor: User, ends: tuple[Item, Item], confirmed: ConfirmationStamp
) -> None:
    """Mark the open suggestions of the pair (of any model) accepted, so they are not offered again."""
    first, second = pair_key(*ends)
    rows = (
        await session.execute(
            select(EntitySuggestion).where(
                EntitySuggestion.status == STATUS_SUGGESTED,
                EntitySuggestion.source_issue_id == (first[1] if first[0] == ITEM_ISSUE else None),
                EntitySuggestion.source_wiki_page_id == (first[1] if first[0] == ITEM_WIKI_PAGE else None),
                EntitySuggestion.target_issue_id == (second[1] if second[0] == ITEM_ISSUE else None),
                EntitySuggestion.target_wiki_page_id == (second[1] if second[0] == ITEM_WIKI_PAGE else None),
            )
        )
    ).scalars()
    for row in rows:
        row.status = STATUS_ACCEPTED
        row.decided_by_id = actor.id
        row.decided_at = confirmed.confirmed_at
        row.decided_via_api_key_id = confirmed.confirmed_via_api_key_id
        row.decided_on_behalf_of_id = confirmed.confirmed_on_behalf_of_id


# -- the operations -------------------------------------------------------------------


async def add_typed_link(
    session: AsyncSession,
    actor: User,
    source: Item,
    target: Item,
    link_type: str | None,
    *,
    provenance: Stamp | None = None,
    confirmed: ConfirmationStamp | None = None,
) -> TypedLink:
    """Store a typed link from *source* to *target* as *actor* (see the module docstring); flushes, no commit.

    *provenance* and *confirmed* replace the deliberate act's stamp (accepting
    a suggestion passes origin ``similarity``, confirmed by the decider).
    """
    from specivo.services.provenance import confirmation_stamp

    _require_pair(source, target)
    value = typed_link_type(link_type)
    await require_visible(session, actor, [source, target])
    source_project_id, source_ref, target_project_id, target_ref = await _ends(session, source, target)
    await require_permission(session, actor, source, target, source_project_id)
    link = await _insert(session, (source, target), (source_project_id, target_project_id), target_ref, value)
    columns = (provenance or stamp(actor)).columns()
    if confirmed is not None:
        columns.update(confirmed.columns())
    for name, column_value in columns.items():
        setattr(link, name, column_value)
    await _accept_pending(session, actor, (source, target), confirmed or confirmation_stamp(actor))
    await session.flush()
    return TypedLink(link, source, target, source_ref, target_ref, source_project_id, target_project_id)


def parse_link_id(text: str | int) -> int | None:
    """The row id of ``link:12`` or ``12``; None for anything else."""
    raw = str(text).strip().removeprefix(EDGE_PREFIX)
    if not raw.isdigit() or len(raw) > 18:
        return None
    return int(raw)


async def get_typed_link(session: AsyncSession, actor: User, link_id: int) -> TypedLink:
    """The typed link *link_id* with both ends visible to *actor*; 404 otherwise (the same answer for both)."""
    link = await session.get(EntityLink, link_id)
    if link is None or link.kind != KIND_TYPED_LINK:
        raise NotFoundError(_("Link not found"))
    source_id = link.source_issue_id if link.source_type == ITEM_ISSUE else link.source_wiki_page_id
    target_id = link.target_issue_id if link.target_type == ITEM_ISSUE else link.target_wiki_page_id
    if source_id is None or target_id is None:
        raise NotFoundError(_("Link not found"))
    source: Item = (link.source_type, source_id)
    target: Item = (link.target_type, target_id)
    try:
        await require_visible(session, actor, [source, target])
        source_project_id, source_ref, target_project_id, target_ref = await _ends(session, source, target)
    except NotFoundError:
        raise NotFoundError(_("Link not found")) from None
    return TypedLink(link, source, target, source_ref, target_ref, source_project_id, target_project_id)


async def remove_typed_link(session: AsyncSession, actor: User, link_id: int) -> TypedLink:
    """Delete the typed link *link_id* as *actor*; flushes, no commit.

    The suggestion it may have come from stays accepted, so the pair is not suggested again.
    """
    found = await get_typed_link(session, actor, link_id)
    await require_permission(session, actor, found.source, found.target, found.project_id)
    await session.delete(found.link)
    await session.flush()
    return found


async def audit(
    session: AsyncSession, actor: User, event: str, found: TypedLink, channel: str, request: Any = None
) -> None:
    """Write the ``TYPED_LINK_ADDED`` / ``TYPED_LINK_REMOVED`` row of a web or REST change (*channel*: web, api).

    MCP tools write theirs through ``_log_tool`` (``source: mcp``, counted on the agent session).
    """
    from specivo.services.security_audit_service import SecurityAuditService

    await SecurityAuditService().log_event(
        session,
        event,
        user_id=actor.id,
        resource_type="entity_link",
        resource_id=found.link.id,
        project_id=found.audit_project_id,
        details={**audit_details(found), "source": channel},
        request=request,
    )


async def link_documentation(
    session: AsyncSession, actor: User, issue: Issue, page_ref: str, request: Any = None
) -> None:
    """Link an existing wiki page that documents *issue* from a web documentation prompt."""
    from specivo.services.entity_link_service import resolve_root
    from specivo.services.security_audit_service import AuditEvent

    page = await resolve_root(session, actor, page_ref)
    if page[0] != ITEM_WIKI_PAGE:
        raise not_found()
    link = await add_typed_link(session, actor, page, (ITEM_ISSUE, issue.id), "documents")
    await audit(session, actor, AuditEvent.TYPED_LINK_ADDED, link, "web", request)
