"""The item types of the link graph: one handler per type, and the registry that finds it.

A node of the link graph is ``(type, id)``. Hubs (tag, component, metadata
value, version, sprint, user, concept) live in ``entity_link_nodes``; every
other node is an *item*, and each item type has exactly one handler here:

- ``issue``, ``wiki_page``: the items a read steps through (``expands``).
- ``attachment``, ``commit``, ``pull_request``: leaves, reached from an issue
  or a page and never read further.

- ``meeting``: a meeting (``meeting:ACME/12``; the anchor ``#p41`` names no
  node), read by the meetings' one rule (``meeting_visibility``); a root, and
  a walk or path steps through it. Its edges are ``entity_link_meetings``.
- ``decision``: a decision of the decision log (``decision:ACME/12``). Its
  visibility is the decision log's read rule (``decision_access``:
  ``view_issues`` or ``view_wiki`` in its project), it describes itself with
  its title and status, it can be a root, a walk reads it again on the next
  hop and a path steps through it (``issue -> decision -> page``). Its edges
  are ``entity_link_decisions``; search returns it as ``decision``.

The ref grammar
---------------
Refs are parsed and formatted here and nowhere else: :func:`parse_item_ref`
reads a text into an :class:`~specivo.services.entity_link_refs.ItemRef`
(``RefError`` when it is not one), :func:`format_item_ref` writes the
canonical text, and :func:`item_ref` / :func:`meeting_ref` /
:func:`wiki_ref` / :func:`issue_ref` build one from its parts. The grammar
is spelled out in :mod:`specivo.services.entity_link_refs`; each handler
owns its body (:meth:`ItemType.parse_body`, :meth:`ItemType.format_body`)
and the anchor kinds it takes (``anchor_kinds``). The ``@<time>`` ending is
reserved and refused. Which project a key names (a current key or a retired
alias) is :mod:`specivo.services.project_keys`.

A handler answers these questions about its type, always for one reader and
in batches:

- :meth:`ItemType.parse_ref`: the lenient reading of a ``get_links`` root
  (``ACME-12``, ``wiki:ACME/slug``, ``attachment:7``, ``commit:<sha>``,
  ``pr:3``): what identifies the item, ``None`` when the ref is not of this
  type, and ``ValueError`` when it is of this type but malformed. Pure: no
  database. It reads the same bodies as the grammar; an issue also takes the
  legacy forms the issue lookup judges (a bare id). :meth:`ItemType.resolve`
  then turns that into a node the reader may see (``get_links`` roots: only
  issues and wiki pages; the others are not found). The other types parse
  their refs so an issue key never claims them.
- :meth:`ItemType.load_visible`: the subset of some ids the reader may see,
  with the same permission checks as the rest of the product. The reader
  (``entity_link_reader.GraphReader``) caches the answers per type.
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
edge readers (``entity_link_frontier.frontier_edges`` and the batched path readers
of ``entity_link_query``), which are separate on purpose.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, override

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, PermissionDeniedError
from specivo.core.sql_ids import id_in
from specivo.models.attachment import Attachment
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import admin_reaches
from specivo.services.entity_link_refs import (
    ANCHOR_COMMENT,
    ANCHOR_NOT_ALLOWED,
    ANCHOR_PASSAGE,
    MALFORMED,
    PROJECT_KEY_RE,
    UNKNOWN_TYPE,
    Anchor,
    ItemRef,
    RefError,
    parse_anchor,
    parse_number,
    split_endings,
)

if TYPE_CHECKING:
    from specivo.services.entity_link_model import LinkNode, NodeKey

ISSUE = "issue"
WIKI_PAGE = "wiki_page"
ATTACHMENT = "attachment"
COMMIT = "commit"
PULL_REQUEST = "pull_request"
MEETING = "meeting"
DECISION = "decision"

_SHA = re.compile(r"[0-9a-f]{4,40}")
_ISSUE_KEY = re.compile(r"([A-Za-z][A-Za-z0-9_]{0,127})-(\d{1,10})")


class UnknownItemTypeError(NotFoundError):
    """A node type that is neither a registered item type nor a hub."""

    def __init__(self, node_type: str) -> None:
        super().__init__(f"Unknown item type {node_type!r}")
        self.node_type = node_type


class VisibilityReader(Protocol):
    """What a handler needs of ``entity_link_reader.GraphReader``: the reader, and its cached answers."""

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
    # The anchors a ref of this type may carry (``entity_link_refs.ANCHOR_*``).
    anchor_kinds: ClassVar[frozenset[str]] = frozenset()

    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``(project key, key)`` of the body after the scheme; ``RefError`` when malformed."""
        try:
            return None, self._parse_rest(rest.strip())
        except RefError:
            raise
        except ValueError as exc:
            raise RefError(MALFORMED, str(exc)) from None

    def format_body(self, project_key: str | None, key: Any) -> str:  # noqa: ARG002 - the types without a key
        """The body after the scheme: the inverse of :meth:`parse_body`."""
        return str(key)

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

    anchor_kinds = frozenset({ANCHOR_COMMENT})

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``ACME-12`` gives ``("ACME", 12)``."""
        match = _ISSUE_KEY.fullmatch(rest.strip())
        if match is None:
            raise RefError(MALFORMED, "An issue ref is KEY-<number>, e.g. ACME-12")
        return match.group(1).upper(), parse_number(match.group(2), "An issue number")

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}-{key}"

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, check_module_permission

        issue = await IssueService().get_by_display_key(session, parsed.upper(), user=user)
        if not await check_module_permission(session, user, issue.project_id, Permission.VIEW_ISSUES):
            raise NotFoundError(f"Issue {parsed!r} not found")
        return (ISSUE, issue.id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        from specivo.services.issue_module_clause import module_visible_issues_clause

        stmt = select(Issue.id).where(id_in(Issue.id, ids))
        stmt = stmt.where(await module_visible_issues_clause(reader.session, reader.user))
        return set((await reader.session.execute(stmt)).scalars().all())

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_model import LinkNode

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
            .where(id_in(Issue.id, ids))
        ):
            out[(ISSUE, issue_id)] = LinkNode(key, ISSUE, subject, status, issue_url(key), project_key)
        return out


class WikiPageType(ItemType):
    name = WIKI_PAGE
    scheme = "wiki"
    expands = True
    rootable = True
    search_result_type = "wiki"
    anchor_kinds = frozenset({ANCHOR_COMMENT})

    @override
    def _parse_rest(self, rest: str) -> tuple[str, str]:
        """``wiki:ACME/slug`` gives ``("ACME", "slug")``."""
        if "/" not in rest:
            raise ValueError("A wiki ref is 'wiki:PROJECT_KEY/slug'")
        project_key, slug = rest.split("/", 1)
        return project_key, slug

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``ACME/release-process`` gives ``("ACME", "release-process")``: the slug as written, slashes trimmed."""
        project_key, slug = keyed_body(rest, "A wiki ref is wiki:KEY/<slug>, e.g. wiki:ACME/release-process")
        slug = slug.strip().strip("/").strip()
        if not slug:
            raise RefError(MALFORMED, "A wiki ref is wiki:KEY/<slug>, e.g. wiki:ACME/release-process")
        return project_key, slug

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"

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
        from specivo.services.permission_service import ModuleAccess, Permission, module_access
        from specivo.services.project_service import ProjectService
        from specivo.services.wiki_service import WikiService

        project_key, slug = parsed
        project_service = ProjectService()
        try:
            project = await project_service.get_by_key(session, project_key.upper())
            await project_service.require_project_access(session, project, user)
        except NotFoundError:
            # The key as written: the stored one would name a hidden project (or a retired key's new name).
            raise NotFoundError(f"Project '{project_key}' not found") from None
        answer = await module_access(session, user, project.id, Permission.VIEW_WIKI)
        if answer is ModuleAccess.MODULE_DISABLED:
            raise NotFoundError(f"Wiki page '{slug}' not found")
        if answer is ModuleAccess.DENIED:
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
                .where(id_in(WikiPage.id, ids), WikiPage.deleted_at.is_(None))
            )
        ).all()
        projects = {project.id: project for _, project in rows}
        granted = await projects_granting(
            reader.session, reader.user, projects.values(), Permission.VIEW_WIKI, module=True
        )
        return {page_id for page_id, project in rows if project.id in granted}

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_model import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for page_id, slug, title, project_key in await session.execute(
            select(WikiPage.id, WikiPage.slug, WikiPage.title, Project.key)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .join(Project, Project.id == Wiki.project_id)
            .where(id_in(WikiPage.id, ids))
        ):
            out[(WIKI_PAGE, page_id)] = LinkNode(
                wiki_ref(project_key, slug), WIKI_PAGE, title, None, wiki_url(project_key, slug), project_key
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
        """Apply the download rules: issue files follow their issues and wiki files follow live pages."""
        from specivo.services.attachment_view_rules import issue_comment_parents
        from specivo.services.wiki_read_rule import COMMENT_CONTAINER, PAGE_CONTAINER, readable_wiki_containers

        if reader.user.is_anonymous:
            # The API leaves attachments out of every anonymous response.
            return set()
        session = reader.session
        rows = (
            await session.execute(
                select(Attachment.id, Attachment.container_type, Attachment.container_id).where(
                    id_in(Attachment.id, ids)
                )
            )
        ).all()
        comments = await issue_comment_parents(session, {cid for _, ctype, cid in rows if ctype == "Journal"})
        await reader.load(
            [(ISSUE, cid) for _, ctype, cid in rows if ctype == "Issue"]
            + [(ISSUE, issue_id) for issue_id, _, _ in comments.values()]
        )
        wiki_keys = [(ctype, cid) for _, ctype, cid in rows if ctype == PAGE_CONTAINER]
        wiki_keys.extend((ctype, cid) for _, ctype, cid in rows if ctype == COMMENT_CONTAINER and cid not in comments)
        wiki = await readable_wiki_containers(session, reader.user, wiki_keys)

        def issue_comment(cid: int) -> bool:
            issue_id, project_id, is_private = comments[cid]
            return reader.visible((ISSUE, issue_id)) and (not is_private or admin_reaches(reader.user, project_id))

        def visible(ctype: str, cid: int) -> bool:
            if (ctype, cid) in wiki:
                return True
            if ctype == "Issue":
                return reader.visible((ISSUE, cid))
            return ctype == "Journal" and cid in comments and issue_comment(cid)

        return {attachment_id for attachment_id, ctype, cid in rows if visible(ctype, cid)}

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_model import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for attachment_id, filename in await session.execute(
            select(Attachment.id, Attachment.filename).where(id_in(Attachment.id, ids))
        ):
            out[(ATTACHMENT, attachment_id)] = LinkNode(
                item_ref(ATTACHMENT, None, attachment_id),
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
                select(IssueCommitLink.commit_id, IssueCommitLink.issue_id).where(id_in(IssueCommitLink.commit_id, ids))
            )
        ).all()
        return await _linked_to_visible_issue(reader, pairs)

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.models.repository import RepositoryCommit
        from specivo.services.entity_link_model import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for commit_id, sha, message, url in await session.execute(
            select(RepositoryCommit.id, RepositoryCommit.sha, RepositoryCommit.message, RepositoryCommit.url).where(
                id_in(RepositoryCommit.id, ids)
            )
        ):
            first = (message or "").splitlines()[0] if message else ""
            out[(COMMIT, commit_id)] = LinkNode(item_ref(COMMIT, None, sha[:12]), COMMIT, first, None, url or None)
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
                    id_in(IssuePullRequestLink.pull_request_id, ids)
                )
            )
        ).all()
        return await _linked_to_visible_issue(reader, pairs)

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.models.repository import PullRequest
        from specivo.services.entity_link_model import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for pr_id, number, title, url, state in await session.execute(
            select(PullRequest.id, PullRequest.number, PullRequest.title, PullRequest.url, PullRequest.state).where(
                id_in(PullRequest.id, ids)
            )
        ):
            out[(PULL_REQUEST, pr_id)] = LinkNode(
                item_ref(PULL_REQUEST, None, pr_id), PULL_REQUEST, f"#{number} {title}".strip(), state, url or None
            )
        return out


class MeetingType(ItemType):
    """A meeting (``meeting:ACME/12``); a passage of it is an anchor (``meeting:ACME/12#p41``); see the module doc."""

    name = MEETING
    scheme = "meeting"
    expands = True
    rootable = True
    anchor_kinds = frozenset({ANCHOR_PASSAGE})

    @override
    def _parse_rest(self, rest: str) -> tuple[str, int]:
        project_key, number = keyed_body(rest, "A meeting ref is meeting:KEY/<number>, e.g. meeting:ACME/12")
        return project_key, parse_number(number.strip(), "A meeting number")

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``ACME/12`` gives ``("ACME", 12)``."""
        return self._parse_rest(rest.strip())

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        from specivo.services.meeting_lookup import find_meeting

        project_key, number = parsed
        try:
            _project, meeting = await find_meeting(session, project_key, number, user)
        except NotFoundError, PermissionDeniedError, AnonymousAccessDeniedError:
            raise NotFoundError(f"Meeting {meeting_ref(project_key, number)!r} not found") from None
        return (MEETING, meeting.id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        from specivo.services.meeting_visibility import visible_ids

        return await visible_ids(reader.session, reader.user, ids)

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_model import LinkNode

        columns = (
            Meeting.id,
            Meeting.number,
            Meeting.title,
            Meeting.status,
            Meeting.starts_at,
            Meeting.transcript_status,
        )
        rows = await session.execute(
            select(*columns, Project.key).join(Project, Project.id == Meeting.project_id).where(id_in(Meeting.id, ids))
        )
        return {
            (MEETING, mid): LinkNode(
                meeting_ref(key, n), MEETING, title, status, meeting_url(key, n), key, date=start, transcript=transcript
            )
            for mid, n, title, status, start, transcript, key in rows.all()
        }


class DecisionType(ItemType):
    """A decision of the decision log (``decision:ACME/12``); see the module docstring."""

    name = DECISION
    scheme = "decision"
    expands = True
    rootable = True
    search_result_type = "decision"

    @override
    def _parse_rest(self, rest: str) -> tuple[str, int]:
        project_key, number = keyed_body(rest, "A decision ref is decision:KEY/<number>, e.g. decision:ACME/12")
        return project_key, parse_number(number.strip(), "A decision number")

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``ACME/12`` gives ``("ACME", 12)``."""
        return self._parse_rest(rest.strip())

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"

    @override
    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        """The decision, if *user* may read its project's decisions; a hidden project is the missing one's 404."""
        from specivo.services.decision_access import decision_not_found, project_for_reader

        project_key, number = parsed
        project = await project_for_reader(session, user, project_key)
        decision_id = await session.scalar(
            select(Decision.id).where(Decision.project_id == project.id, Decision.number == number)
        )
        if decision_id is None:
            raise decision_not_found()
        return (DECISION, decision_id)

    @override
    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        from specivo.services.decision_access import readable_project_ids

        rows = (
            await reader.session.execute(
                select(Decision.id, Project)
                .join(Project, Project.id == Decision.project_id)
                .where(id_in(Decision.id, ids))
            )
        ).all()
        readable = await readable_project_ids(reader.session, reader.user, {p.id: p for _, p in rows}.values())
        return {decision_id for decision_id, project in rows if project.id in readable}

    @override
    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        from specivo.services.entity_link_model import LinkNode

        out: dict[NodeKey, LinkNode] = {}
        for decision_id, number, title, status, project_key in await session.execute(
            select(Decision.id, Decision.number, Decision.title, Decision.status, Project.key)
            .join(Project, Project.id == Decision.project_id)
            .where(id_in(Decision.id, ids))
        ):
            out[(DECISION, decision_id)] = LinkNode(
                decision_ref(project_key, number),
                DECISION,
                title,
                status,
                decision_url(project_key, number),
                project_key,
            )
        return out


def keyed_body(rest: str, message: str) -> tuple[str, str]:
    """``("ACME", "<rest>")`` of ``ACME/<rest>``, the key in upper case; ``RefError`` without a key."""
    project_key, sep, tail = rest.strip().partition("/")
    project_key = project_key.strip()
    if not sep or PROJECT_KEY_RE.fullmatch(project_key) is None:
        raise RefError(MALFORMED, message)
    return project_key.upper(), tail


async def _linked_to_visible_issue(reader: VisibilityReader, pairs: Iterable[Any]) -> set[Any]:
    """The items of ``(item id, issue id)`` *pairs* with at least one issue the reader may see."""
    pairs = list(pairs)
    await reader.load([(ISSUE, issue_id) for _, issue_id in pairs])
    return {item_id for item_id, issue_id in pairs if reader.visible((ISSUE, issue_id))}


# The registry, in the order the reader loads and describes the types.
ITEM_TYPES: dict[str, ItemType] = {
    handler.name: handler
    for handler in (
        IssueType(),
        WikiPageType(),
        AttachmentType(),
        CommitType(),
        PullRequestType(),
        MeetingType(),
        DecisionType(),
    )
}
# The types a walk reads again on the next hop and a path steps through.
EXPANDING_TYPES = frozenset(name for name, handler in ITEM_TYPES.items() if handler.expands)
_SCHEMES = frozenset(handler.scheme for handler in ITEM_TYPES.values() if handler.scheme)
_BY_SCHEME = {handler.scheme: handler for handler in ITEM_TYPES.values() if handler.scheme}
_BY_SEARCH_RESULT = {
    handler.search_result_type: name for name, handler in ITEM_TYPES.items() if handler.search_result_type
}


def item_type(node_type: str) -> ItemType:
    """The handler of *node_type*; :class:`UnknownItemTypeError` (not found) for anything else."""
    try:
        return ITEM_TYPES[node_type]
    except KeyError:
        raise UnknownItemTypeError(node_type) from None


def item_type_of_search_hit(result_type: str) -> str | None:
    """The node type of a search hit's ``result_type`` (``wiki`` is ``wiki_page``), or None."""
    return _BY_SEARCH_RESULT.get(result_type)


def _article(name: str) -> str:
    words = name.replace("_", " ")
    return f"{'An' if words[0] in 'aeiou' else 'A'} {words}"


def parse_item_ref(text: str) -> ItemRef:
    """The :class:`ItemRef` *text* is; ``RefError`` (a ``ValueError`` with a code) when it is none.

    ``issue:`` is optional before an issue key. A scheme no item type has
    (``tag:``, ``chat:``) is ``unknown_type``; an anchor the type does not
    take is ``anchor_not_allowed``; an ``@<time>`` ending is
    ``unsupported_time``. Pure: no database, so the answer says nothing about
    what exists.
    """
    from specivo.services import plan_refs  # the grammar's types that are no graph nodes

    body, anchor_text = split_endings(text)
    scheme, sep, rest = body.partition(":")
    scheme = scheme.strip().lower()
    if not sep or scheme == "issue":
        handler: ItemType = ITEM_TYPES[ISSUE]
        rest = rest if sep else body
    elif (found := _BY_SCHEME.get(scheme) or plan_refs.BY_SCHEME.get(scheme)) is None:
        raise RefError(UNKNOWN_TYPE, f"'{scheme}:' is not a kind of item")
    else:
        handler = found
    project_key, key = handler.parse_body(rest)
    anchor = parse_anchor(anchor_text) if anchor_text is not None else None
    if anchor is not None and anchor.kind not in handler.anchor_kinds:
        raise RefError(ANCHOR_NOT_ALLOWED, f"{_article(handler.name)} ref takes no '#{anchor.text}' anchor")
    return ItemRef(handler.name, project_key, key, anchor)


def format_item_ref(ref: ItemRef) -> str:
    """The canonical text of *ref*: the scheme in lower case, the key as parsed, ``#<anchor>`` when there is one."""
    from specivo.services.plan_refs import REF_ONLY_TYPES

    handler = REF_ONLY_TYPES.get(ref.type) or item_type(ref.type)
    body = handler.format_body(ref.project_key, ref.key)
    text = f"{handler.scheme}:{body}" if handler.scheme else body
    return text if ref.anchor is None else f"{text}#{ref.anchor.text}"


def item_ref(node_type: str, project_key: str | None, key: Any, anchor: Anchor | None = None) -> str:
    """The canonical text of the ref of an item from its parts (and of a place in it, with *anchor*)."""
    return format_item_ref(ItemRef(node_type, project_key, key, anchor))


def issue_ref(project_key: str, number: int, comment: int | None = None) -> str:
    """``ACME-12``, or ``ACME-12#3`` for its comment 3."""
    return item_ref(ISSUE, project_key, number, Anchor(ANCHOR_COMMENT, comment) if comment is not None else None)


def wiki_ref(project_key: str, slug: str, comment: int | None = None) -> str:
    """``wiki:ACME/slug``, or ``wiki:ACME/slug#2`` for its comment 2."""
    return item_ref(WIKI_PAGE, project_key, slug, Anchor(ANCHOR_COMMENT, comment) if comment is not None else None)


def meeting_ref(project_key: str, number: int, passage: int | None = None) -> str:
    """``meeting:ACME/12``, or ``meeting:ACME/12#p41`` for its passage 41."""
    return item_ref(MEETING, project_key, number, Anchor(ANCHOR_PASSAGE, passage) if passage is not None else None)


def decision_ref(project_key: str, number: int) -> str:
    """``decision:ACME/12``."""
    return item_ref(DECISION, project_key, number)


def issue_url(display_key: str) -> str:
    """The page of issue ``ACME-12``."""
    return f"/issue/{display_key}/"


def wiki_url(project_key: str, slug: str) -> str:
    """The page of a wiki page."""
    return f"/projects/{project_key}/wiki/{slug}/"


def meeting_url(project_key: str, number: int) -> str:
    """The page of a meeting."""
    return f"/projects/{project_key}/meetings/{number}/"


def decision_url(project_key: str, number: int) -> str:
    """The page of a decision."""
    return f"/projects/{project_key}/decisions/{number}/"


async def resolve_item_ref(session: AsyncSession, user: User, ref: str) -> NodeKey:
    """The issue, page, decision or meeting *ref* names, if *user* may see it; see ``entity_link_service.resolve_root``.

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
