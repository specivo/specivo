"""The item types of the link graph: one handler per type, and the registry that finds it.

A node of the link graph is ``(type, id)``. Hubs (tag, component, metadata
value, version, sprint, user, concept) live in ``entity_link_nodes``; every
other node is an *item*, and each item type has exactly one handler here:

- ``issue``, ``wiki_page``: the items a read steps through (``expands``).
- ``attachment``, ``commit``, ``pull_request``: leaves, reached from an issue
  or a page and never read further.

A handler answers three questions about its type, always for one reader and
in batches:

- :meth:`ItemType.parse_ref`: the textual ref (``ACME-12``,
  ``wiki:ACME/slug``, ``attachment:7``, ``commit:<sha>``, ``pr:3``) to what
  identifies the item, ``None`` when the ref is not of this type, and
  ``ValueError`` when it is of this type but malformed. Pure: no database.
  :meth:`ItemType.resolve` then turns that into a node the reader may see
  (``get_links`` roots: only issues and wiki pages; the others are not found).
- :meth:`ItemType.load_visible`: the subset of some ids the reader may see,
  with the same permission checks as the rest of the product. The reader
  (``entity_link_service._Reader``) caches the answers per type.
- :meth:`ItemType.describe`: the display data (``LinkNode``) of some ids.

``entity_link_service`` (the reader's ``load`` / ``visible``, the node
descriptions, ``resolve_root``, whether a node expands) and
``entity_link_query`` (which nodes a path steps through, search hits) dispatch
through :func:`item_type`. An unknown type raises :class:`UnknownItemTypeError`,
a ``NotFoundError``.

Adding a type
-------------
Write one ``ItemType`` subclass with its ``name``, ``parse_ref``, ``resolve``
(if it can be a root), ``load_visible`` and ``describe``, and add an instance
to :data:`ITEM_TYPES`. The edges that reach the new type are written by the
edge readers (``entity_link_service._raw_edges`` and the batched path readers
of ``entity_link_query``), which are separate on purpose.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, override

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.lookups import IssueStatus
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import admin_reaches

if TYPE_CHECKING:
    from specivo.services.entity_link_service import LinkNode, NodeKey

ISSUE = "issue"
WIKI_PAGE = "wiki_page"
ATTACHMENT = "attachment"
COMMIT = "commit"
PULL_REQUEST = "pull_request"

_SHA = re.compile(r"[0-9a-f]{4,40}")


class UnknownItemTypeError(NotFoundError):
    """A node type that is neither a registered item type nor a hub."""

    def __init__(self, node_type: str) -> None:
        super().__init__(f"Unknown item type {node_type!r}")
        self.node_type = node_type


class VisibilityReader(Protocol):
    """What a handler needs of ``entity_link_service._Reader``: the reader, and its cached answers."""

    session: AsyncSession
    user: User

    async def load(self, nodes: Iterable[NodeKey]) -> None: ...

    def visible(self, node: NodeKey) -> bool: ...


class ItemType:
    """One item type of the link graph; see the module docstring."""

    name: ClassVar[str]
    # The scheme of its refs (``wiki`` in ``wiki:ACME/slug``); None for an issue, which has none.
    scheme: ClassVar[str | None] = None
    # Read again on the next hop of a walk, and stepped through by a path.
    expands: ClassVar[bool] = False
    # The ``result_type`` of a search hit of this type, if search returns it.
    search_result_type: ClassVar[str | None] = None
    # Can be the root of a read (``resolve_root``); the other types are not found there.
    rootable: ClassVar[bool] = False
    # Ids of this Python type are shown without a check and described elsewhere (a hand-entered SHA).
    unchecked_id: ClassVar[type | None] = None

    def parse_ref(self, ref: str) -> Any | None:
        """What *ref* names if it is of this type; None if it is not; ValueError if malformed."""
        scheme, sep, rest = ref.partition(":")
        if not sep or scheme.strip().lower() != self.scheme:
            return None
        return self._parse_rest(rest.strip())

    def _parse_rest(self, rest: str) -> Any:
        raise NotImplementedError

    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        """The node *parsed* (from *ref*) names, if *user* may see it; only a ``rootable`` type has one."""
        raise NotImplementedError

    def needs_no_check(self, node_id: Any) -> bool:
        """A node shown without a visibility check or a description here (a hand-entered commit SHA)."""
        return self.unchecked_id is not None and isinstance(node_id, self.unchecked_id)

    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        """The ids of *ids* that the reader may see."""
        raise NotImplementedError

    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        """The display data of *ids*; an id that no longer exists is left out."""
        raise NotImplementedError


class IssueType(ItemType):
    name = ISSUE
    expands = True
    rootable = True
    search_result_type = "issue"

    @override
    def parse_ref(self, ref: str) -> str | None:
        """``ACME-12`` or ``issue:ACME-12`` (any case); a ref of another item type is not an issue.

        Anything else is taken as an issue key and judged by the lookup, as
        before there was a registry: a malformed key is "not found" there.
        """
        if ref.lower().startswith("issue:"):
            return ref[len("issue:") :]
        scheme, sep, _rest = ref.partition(":")
        if sep and scheme.strip().lower() in _SCHEMES:
            return None
        return ref

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, check_permission

        issue = await IssueService().get_by_display_key(session, parsed.upper(), user=user)
        if not await check_permission(user, issue.project_id, Permission.VIEW_ISSUES, session):
            raise NotFoundError(f"Issue {parsed!r} not found")
        return (ISSUE, issue.id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        from specivo.services.issue_service import IssueService

        stmt = select(Issue.id).where(Issue.id.in_(ids))
        clause = await IssueService().visible_issues_clause(reader.session, reader.user)
        if clause is not None:
            stmt = stmt.where(clause)
        return set((await reader.session.execute(stmt)).scalars().all())

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_service import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for issue_id, key, subject, status, project_key in await session.execute(
            select(
                Issue.id,
                func.concat(Issue.project_key, "-", Issue.sequence_number),
                Issue.subject,
                IssueStatus.name,
                Issue.project_key,
            )
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(Issue.id.in_(ids))
        ):
            out[(ISSUE, issue_id)] = LinkNode(key, ISSUE, subject, status, f"/issue/{key}/", project_key)
        return out


class WikiPageType(ItemType):
    name = WIKI_PAGE
    scheme = "wiki"
    expands = True
    rootable = True
    search_result_type = "wiki"

    @override
    def _parse_rest(self, rest: str) -> tuple[str, str]:
        """``wiki:ACME/slug`` gives ``("ACME", "slug")``."""
        if "/" not in rest:
            raise ValueError("A wiki ref is 'wiki:PROJECT_KEY/slug'")
        project_key, slug = rest.split("/", 1)
        return project_key, slug

    @override
    def parse_ref(self, ref: str) -> tuple[str, str] | None:
        # Only the scheme is matched without regard to space: the rest is kept as written.
        if not ref.lower().startswith("wiki:"):
            return None
        return self._parse_rest(ref[len("wiki:") :])

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        """A page of a wiki the user may read; a wiki they may not read is refused like the wiki pages."""
        from specivo.core.exceptions import PermissionDeniedError
        from specivo.services.permission_service import Permission, check_permission
        from specivo.services.project_service import ProjectService
        from specivo.services.wiki_service import WikiService

        project_key, slug = parsed
        project_service = ProjectService()
        project = await project_service.get_by_key(session, project_key.upper())
        await project_service.require_project_access(session, project, user)
        enabled = await session.scalar(
            select(EnabledModule.id).where(EnabledModule.project_id == project.id, EnabledModule.name == "wiki")
        )
        if enabled is None:
            raise NotFoundError(f"Wiki page '{slug}' not found")
        if not await check_permission(user, project.id, Permission.VIEW_WIKI, session):
            raise PermissionDeniedError("You do not have permission to view wiki pages")
        page, _content = await WikiService().get_page(session, project.id, slug.strip("/"))
        return (WIKI_PAGE, page.id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        from specivo.services.permission_service import Permission, projects_granting

        rows = (
            await reader.session.execute(
                select(WikiPage.id, Project)
                .join(Wiki, Wiki.id == WikiPage.wiki_id)
                .join(Project, Project.id == Wiki.project_id)
                .join(EnabledModule, and_(EnabledModule.project_id == Project.id, EnabledModule.name == "wiki"))
                .where(WikiPage.id.in_(ids), WikiPage.deleted_at.is_(None))
            )
        ).all()
        projects = {project.id: project for _, project in rows}
        granted = await projects_granting(reader.session, reader.user, projects.values(), Permission.VIEW_WIKI)
        return {page_id for page_id, project in rows if project.id in granted}

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_service import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for page_id, slug, title, project_key in await session.execute(
            select(WikiPage.id, WikiPage.slug, WikiPage.title, Project.key)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .join(Project, Project.id == Wiki.project_id)
            .where(WikiPage.id.in_(ids))
        ):
            out[(WIKI_PAGE, page_id)] = LinkNode(
                f"wiki:{project_key}/{slug}",
                WIKI_PAGE,
                title,
                None,
                f"/projects/{project_key}/wiki/{slug}/",
                project_key,
            )
        return out


def _positive_id(rest: str, message: str) -> int:
    if not rest.isdigit() or int(rest) <= 0:
        raise ValueError(message)
    return int(rest)


class AttachmentType(ItemType):
    name = ATTACHMENT
    scheme = "attachment"

    @override
    def _parse_rest(self, rest: str) -> int:
        return _positive_id(rest, "An attachment ref is 'attachment:<id>'")

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        """As for downloads: a file follows its container (an issue, a page, or a comment's issue)."""
        if reader.user.is_anonymous:
            # The API leaves attachments out of every anonymous response.
            return set()
        session = reader.session
        rows = (
            await session.execute(
                select(Attachment.id, Attachment.container_type, Attachment.container_id).where(Attachment.id.in_(ids))
            )
        ).all()
        journal_ids = {cid for _, ctype, cid in rows if ctype == "Journal"}
        journal_parent: dict[int, tuple[int | None, int, bool]] = {}
        if journal_ids:
            for jid, issue_id, project_id, is_private in await session.execute(
                select(Journal.id, Journal.issue_id, Journal.project_id, Journal.is_private).where(
                    Journal.id.in_(journal_ids)
                )
            ):
                journal_parent[jid] = (issue_id, project_id, is_private)
        await reader.load(
            [(ISSUE, cid) for _, ctype, cid in rows if ctype == "Issue"]
            + [(ISSUE, p[0]) for p in journal_parent.values() if p[0] is not None]
        )
        await reader.load([(WIKI_PAGE, cid) for _, ctype, cid in rows if ctype == "WikiPage"])
        visible: set[Any] = set()
        for attachment_id, ctype, cid in rows:
            if ctype == "Issue":
                ok = reader.visible((ISSUE, cid))
            elif ctype == "WikiPage":
                ok = reader.visible((WIKI_PAGE, cid))
            elif ctype == "Journal" and cid in journal_parent:
                issue_id, journal_project_id, is_private = journal_parent[cid]
                # As for downloads (``AttachmentService.can_view_container``):
                # a comment's file follows its issue, a private note's is for
                # admins only, and files on wiki comments are for admins only;
                # an admin's project-limited key reaches only its projects.
                admin = admin_reaches(reader.user, journal_project_id)
                ok = admin if issue_id is None else reader.visible((ISSUE, issue_id)) and (not is_private or admin)
            else:
                ok = False
            if ok:
                visible.add(attachment_id)
        return visible

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_service import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for attachment_id, filename in await session.execute(
            select(Attachment.id, Attachment.filename).where(Attachment.id.in_(ids))
        ):
            out[(ATTACHMENT, attachment_id)] = LinkNode(
                f"attachment:{attachment_id}",
                ATTACHMENT,
                filename,
                None,
                f"/api/v1/attachments/{attachment_id}/download/",
            )
        return out


class CommitType(ItemType):
    """A repository commit (an int id), or a hand-entered SHA no repository knows (``"<sha12>"``)."""

    name = COMMIT
    scheme = "commit"

    @override
    def _parse_rest(self, rest: str) -> str:
        sha = rest.lower()
        if not _SHA.fullmatch(sha):
            raise ValueError("A commit ref is 'commit:<sha>' (4 to 40 hex digits)")
        return sha

    # A hand-entered SHA: shown with the issue it is written on, described by the hubs.
    unchecked_id = str

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        """A commit is visible when one of the issues it is linked to is."""
        from specivo.models.repository import IssueCommitLink

        pairs = (
            await reader.session.execute(
                select(IssueCommitLink.commit_id, IssueCommitLink.issue_id).where(IssueCommitLink.commit_id.in_(ids))
            )
        ).all()
        return await _linked_to_visible_issue(reader, pairs)

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.models.repository import RepositoryCommit
        from specivo.services.entity_link_service import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for commit_id, sha, message, url in await session.execute(
            select(RepositoryCommit.id, RepositoryCommit.sha, RepositoryCommit.message, RepositoryCommit.url).where(
                RepositoryCommit.id.in_(ids)
            )
        ):
            first = (message or "").splitlines()[0] if message else ""
            out[(COMMIT, commit_id)] = LinkNode(f"commit:{sha[:12]}", COMMIT, first, None, url or None)
        return out


class PullRequestType(ItemType):
    name = PULL_REQUEST
    scheme = "pr"

    @override
    def _parse_rest(self, rest: str) -> int:
        return _positive_id(rest, "A pull request ref is 'pr:<id>'")

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        """A pull request is visible when one of the issues it is linked to is."""
        from specivo.models.repository import IssuePullRequestLink

        pairs = (
            await reader.session.execute(
                select(IssuePullRequestLink.pull_request_id, IssuePullRequestLink.issue_id).where(
                    IssuePullRequestLink.pull_request_id.in_(ids)
                )
            )
        ).all()
        return await _linked_to_visible_issue(reader, pairs)

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.models.repository import PullRequest
        from specivo.services.entity_link_service import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for pr_id, number, title, url, state in await session.execute(
            select(PullRequest.id, PullRequest.number, PullRequest.title, PullRequest.url, PullRequest.state).where(
                PullRequest.id.in_(ids)
            )
        ):
            out[(PULL_REQUEST, pr_id)] = LinkNode(
                f"pr:{pr_id}", PULL_REQUEST, f"#{number} {title}".strip(), state, url or None
            )
        return out


async def _linked_to_visible_issue(reader: VisibilityReader, pairs: Iterable[Any]) -> set[Any]:
    """The items of ``(item id, issue id)`` *pairs* with at least one issue the reader may see."""
    pairs = list(pairs)
    await reader.load([(ISSUE, issue_id) for _, issue_id in pairs])
    return {item_id for item_id, issue_id in pairs if reader.visible((ISSUE, issue_id))}


# The registry, in the order the reader loads and describes the types.
ITEM_TYPES: dict[str, ItemType] = {
    handler.name: handler
    for handler in (IssueType(), WikiPageType(), AttachmentType(), CommitType(), PullRequestType())
}
# The types a walk reads again on the next hop and a path steps through.
EXPANDING_TYPES = frozenset(name for name, handler in ITEM_TYPES.items() if handler.expands)
_SCHEMES = frozenset(handler.scheme for handler in ITEM_TYPES.values() if handler.scheme)
_BY_SEARCH_RESULT = {
    handler.search_result_type: name for name, handler in ITEM_TYPES.items() if handler.search_result_type
}


def item_type(node_type: str) -> ItemType:
    """The handler of *node_type*; :class:`UnknownItemTypeError` (not found) for anything else."""
    try:
        return ITEM_TYPES[node_type]
    except KeyError:
        raise UnknownItemTypeError(node_type) from None


def is_item_type(node_type: str) -> bool:
    return node_type in ITEM_TYPES


def item_type_of_search_hit(result_type: str) -> str | None:
    """The node type of a search hit's ``result_type`` (``wiki`` is ``wiki_page``), or None."""
    return _BY_SEARCH_RESULT.get(result_type)


async def resolve_item_ref(session: AsyncSession, user: User, ref: str) -> NodeKey:
    """The issue or wiki page *ref* names, if *user* may see it; see ``entity_link_service.resolve_root``.

    A ref of a type that cannot be a root (``attachment:7``) is not found, as
    is a ref no type claims.
    """
    for handler in ITEM_TYPES.values():
        if not handler.rootable:
            continue
        parsed = handler.parse_ref(ref)
        if parsed is not None:
            return await handler.resolve(session, user, ref, parsed)
    raise NotFoundError(f"Item {ref!r} not found")
