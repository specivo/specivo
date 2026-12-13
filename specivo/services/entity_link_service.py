"""EntityLinkService: the stored graph of links written in text, and reads that merge it with structured links.

Writing
-------
:meth:`EntityLinkService.rebuild_source` makes the ``entity_links`` rows of
one source text (an issue description, a comment, or a wiki page's latest
content) with the links :func:`markdown_service.extract_links` finds in it now.
It is idempotent: rebuilding a source twice gives the same rows. A target that
does not exist yet is stored unresolved (``target_*_id`` NULL, ``target_ref``
kept) and :meth:`EntityLinkService.resolve_incoming` fills it in once the issue
or page is created, renamed or restored.

Both take a transaction-level advisory lock per target project, so a link
parsed while its target is being created is never left unresolved: either the
parse sees the committed target, or the resolver sees the committed link.

Reading
-------
:meth:`EntityLinkService.get_links` returns the neighbours of an issue or a
wiki page: text links from ``entity_links`` merged with relations, parent and
child, attachments, commits and pull requests read live from their own tables.
Everything is filtered for the reader. A neighbour the reader may not see is
left out together with its edge (never shown as "restricted"), as the Markdown
renderer leaves an issue reference the reader may not see unlinked.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    ENTITY_LINKS_DEFAULT_LIMIT,
    ENTITY_LINKS_HUB_MAX_DEPTH,
    ENTITY_LINKS_MAX_EDGES,
    ENTITY_LINKS_MAX_EXPANDED,
    ENTITY_LINKS_MAX_LIMIT,
    ENTITY_LINKS_MAX_PER_SOURCE,
)
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.time_window import TimeWindow
from specivo.models.attachment import Attachment
from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
    KIND_MENTION,
    KIND_TYPED_LINK,
    KIND_WIKI_LINK,
    SOURCE_ISSUE,
    SOURCE_JOURNAL,
    SOURCE_WIKI_PAGE,
    TARGET_ATTACHMENT,
    TARGET_ISSUE,
    TARGET_WIKI_PAGE,
    EntityLink,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage, WikiRedirect
from specivo.services.api_key_scope import admin_reaches, is_global_admin
from specivo.services.entity_link_decisions import DECISION_KINDS, DecisionEdges, frontier_decision_edges
from specivo.services.entity_link_meetings import (
    MEETING_HUB_KINDS,
    MEETING_ITEM_KINDS,
    MeetingEdges,
    frontier_meeting_edges,
)
from specivo.services.entity_link_model import (
    LinkEdge,
    LinkGraph,
    LinkNode,
    NodeKey,
    _RawEdge,
)
from specivo.services.entity_link_nodes import (
    HUB_KINDS,
    HUB_KINDS_OF,
    HUB_TYPES,
    HubReader,
    attachment_counts,
    is_hub_ref,
    item_hub_edges,
    member_kinds,
    resolve_hub_root,
)
from specivo.services.entity_link_people import frontier_people_edges
from specivo.services.entity_link_store import TextLinkRow as _Row
from specivo.services.entity_link_store import delete_text_links, resolve_issue_keys, store_text_links, wiki_link_rows
from specivo.services.entity_link_types import (
    ATTACHMENT,
    COMMIT,
    DECISION,
    EXPANDING_TYPES,
    ISSUE,
    ITEM_TYPES,
    MEETING,
    PULL_REQUEST,
    WIKI_PAGE,
    issue_ref,
    issue_url,
    item_ref,
    item_type,
    resolve_item_ref,
    wiki_ref,
    wiki_url,
)
from specivo.services.link_provenance import fill as fill_provenance
from specivo.services.markdown_service import FoundLink, extract_links
from specivo.services.project_keys import resolve_project_keys

if TYPE_CHECKING:
    from specivo.services.entity_link_time import EdgeClock
    from specivo.services.typed_link_service import TypedLink

logger = logging.getLogger(__name__)

SourceKey = tuple[str, int]

# First key of the two-key advisory lock taken per target project.
_LOCK_NAMESPACE = int(LockNamespace.LINK_TARGET_PROJECT)
# Values per ``IN (...)`` when resolving targets.
_RESOLVE_BATCH = 100

# Read-side kinds. Text kinds are stored; structured kinds are read live.
KIND_RELATION = "relation"
KIND_PARENT = "parent"
KIND_CHILD = "child"
KIND_ATTACHMENT = "attachment"
KIND_COMMIT = "commit"
KIND_PULL_REQUEST = "pull_request"
# A suggested link between two similar items (``link_suggestion_service``): never read unless asked for.
KIND_SIMILAR = "similar"
TEXT_LINK_KINDS = frozenset({KIND_WIKI_LINK, KIND_MENTION, KIND_ATTACHMENT_LINK})
# Kinds stored in ``entity_links``: the text links, and the typed links made by accepting a suggestion.
STORED_LINK_KINDS = TEXT_LINK_KINDS | {KIND_TYPED_LINK}
STRUCTURED_KINDS = frozenset({KIND_RELATION, KIND_PARENT, KIND_CHILD, KIND_ATTACHMENT, KIND_COMMIT, KIND_PULL_REQUEST})
# What the REST API and the web pages read when no kinds are given: links between items (decisions
# and meetings included, ``entity_link_decisions``, ``entity_link_meetings``), no hubs.
ITEM_KINDS = STORED_LINK_KINDS | STRUCTURED_KINDS | DECISION_KINDS | MEETING_ITEM_KINDS
# Every kind a read may name: items, the edges from an issue or page to a tag, metadata value,
# version, sprint, assignee or (opt-in per project) another person who worked on it
# (``entity_link_nodes``, ``entity_link_people``), a meeting's version or sprint, and suggested links.
ALL_KINDS = ITEM_KINDS | HUB_KINDS | MEETING_HUB_KINDS | {KIND_SIMILAR}
# What a read without kinds may return at most: suggestions only ever come when asked for.
DEFAULT_KINDS = ALL_KINDS - {KIND_SIMILAR}
# What ``specivo_get_links`` reads when no types are given: files are counted on the nodes instead.
AGENT_DEFAULT_KINDS = DEFAULT_KINDS - {KIND_ATTACHMENT}

DIRECTIONS = ("in", "out", "both")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Source:
    source_type: str
    source_id: int
    project_id: int
    text: str
    # The entity whose text this is: an issue or a wiki page (a comment's parent).
    owner: NodeKey
    # Files a bare filename may name, as the renderer resolves them for this text.
    file_scope: str  # "issue" (the issue and its comments) or "project" (wiki pages)


def _clip(text: str | None, size: int = 255) -> str | None:
    return text[:size] if text else None


async def _lock_projects(session: AsyncSession, project_ids: Iterable[int | None]) -> None:
    """Take the link lock of each project, in id order so two writers never deadlock."""
    for project_id in sorted({p for p in project_ids if p is not None}):
        await session.execute(select(func.pg_advisory_xact_lock(_LOCK_NAMESPACE, project_id)))


# First keys of the two-key advisory lock taken per source, one per source type.
_SOURCE_LOCK_NAMESPACES = {
    SOURCE_ISSUE: int(LockNamespace.LINK_SOURCE_ISSUE),
    SOURCE_JOURNAL: int(LockNamespace.LINK_SOURCE_JOURNAL),
    SOURCE_WIKI_PAGE: int(LockNamespace.LINK_SOURCE_WIKI_PAGE),
}


async def _lock_source(session: AsyncSession, source_type: str, source_id: int) -> None:
    namespace = _SOURCE_LOCK_NAMESPACES.get(source_type)
    if namespace is None:
        raise ValueError(f"Unknown link source type: {source_type!r}")
    await session.execute(select(func.pg_advisory_xact_lock(namespace, source_id)))


def _instance_origin() -> str | None:
    from specivo.core.config import get_settings

    try:
        return get_settings().app_url
    except Exception:  # outside a configured environment no URL is this instance's  # noqa: BLE001
        return None


class EntityLinkService:
    """Build and read the entity link graph."""

    # -- writing ------------------------------------------------------------

    async def add_typed_link(
        self, session: AsyncSession, actor: User, source: NodeKey, target: NodeKey, link_type: str | None
    ) -> TypedLink:
        """Add a typed link from *source* to *target* as *actor*; see ``typed_link_service.add_typed_link``."""
        from specivo.services.typed_link_service import add_typed_link

        return await add_typed_link(session, actor, source, target, link_type)

    async def remove_typed_link(self, session: AsyncSession, actor: User, link_id: int) -> TypedLink:
        """Remove the typed link *link_id* as *actor*; see ``typed_link_service.remove_typed_link``."""
        from specivo.services.typed_link_service import remove_typed_link

        return await remove_typed_link(session, actor, link_id)

    async def rebuild_source(self, session: AsyncSession, source_type: str, source_id: int) -> int:
        """Make the stored links of one source the links its text holds now.

        A diff, not a replace: a link still in the text keeps its row, so its
        ``created_at`` is when it first appeared in the source.

        A source that no longer exists, or a wiki page in the trash, keeps no
        links. When the source is an issue or a wiki page, links that other
        texts wrote to it before it existed (or under its new slug) are
        resolved too. Returns the number of links stored.

        The source's own lock is taken before its text is read, so two
        rebuilds of one source (a queued one after a save, and a full rebuild
        of the project) run one after the other, and the later one reads the
        text the earlier one could not see yet. Call it in a transaction of
        its own (``rebuild_sources(..., commit_each=True)``) wherever other
        writers may run, so the locks are held only for one source.
        """
        await _lock_source(session, source_type, source_id)
        source = await self._load_source(session, source_type, source_id)
        if source is None:
            await delete_text_links(session, source_type, source_id)
            await self._resolve_self(session, source_type, source_id)
            return 0

        rows = await self._resolve(session, source, extract_links(source.text, _instance_origin()))
        await _lock_projects(session, [source.project_id, *(r.target_project_id for r in rows)])
        await store_text_links(session, source.source_type, source.source_id, source.project_id, rows)
        await session.flush()
        await self._resolve_self(session, source_type, source_id)
        return len(rows)

    async def expand_keys(self, session: AsyncSession, keys: Iterable[SourceKey]) -> list[SourceKey]:
        """Turn the keys ``entity_link_index`` queues into link sources, in a stable order.

        ``("issue_comments", issue_id)`` stands for every comment of the
        issue, and ``("attachment", id)`` for the sources holding an
        unresolved link that names the new file.
        """
        from specivo.services.entity_link_index import ATTACHMENT, ISSUE_COMMENTS

        sources: set[SourceKey] = set()
        for key_type, key_id in keys:
            if key_type in (SOURCE_ISSUE, SOURCE_JOURNAL, SOURCE_WIKI_PAGE):
                sources.add((key_type, key_id))
            elif key_type == ISSUE_COMMENTS:
                rows = await session.execute(
                    select(Journal.id).where(Journal.issue_id == key_id, Journal.notes.is_not(None))
                )
                sources.update((SOURCE_JOURNAL, journal_id) for journal_id in rows.scalars())
            elif key_type == ATTACHMENT:
                sources.update(await self._sources_waiting_for_file(session, key_id))
            else:
                logger.warning("Ignoring unknown link source type %r", key_type)
        return sorted(sources)

    async def _sources_waiting_for_file(self, session: AsyncSession, attachment_id: int) -> set[SourceKey]:
        attachment = (
            await session.execute(
                select(Attachment.filename, Attachment.container_type, Attachment.container_id).where(
                    Attachment.id == attachment_id
                )
            )
        ).one_or_none()
        if attachment is None:
            return set()
        if attachment.container_type == "Issue":
            project_id = await session.scalar(select(Issue.project_id).where(Issue.id == attachment.container_id))
        elif attachment.container_type == "WikiPage":
            project_id = await session.scalar(
                select(Wiki.project_id)
                .join(WikiPage, WikiPage.wiki_id == Wiki.id)
                .where(WikiPage.id == attachment.container_id)
            )
        elif attachment.container_type == "Journal":
            project_id = await session.scalar(
                select(Issue.project_id)
                .join(Journal, Journal.issue_id == Issue.id)
                .where(Journal.id == attachment.container_id)
            )
        else:
            project_id = None
        if project_id is None:
            return set()
        rows = await session.execute(
            select(EntityLink.source_issue_id, EntityLink.source_journal_id, EntityLink.source_wiki_page_id).where(
                EntityLink.kind == KIND_ATTACHMENT_LINK,
                EntityLink.target_project_id == project_id,
                EntityLink.target_ref == attachment.filename,
                EntityLink.target_attachment_id.is_(None),
            )
        )
        found: set[SourceKey] = set()
        for issue_id, journal_id, page_id in rows:
            if issue_id is not None:
                found.add((SOURCE_ISSUE, issue_id))
            elif journal_id is not None:
                found.add((SOURCE_JOURNAL, journal_id))
            elif page_id is not None:
                found.add((SOURCE_WIKI_PAGE, page_id))
        return found

    async def rebuild_sources(
        self, session: AsyncSession, keys: Iterable[SourceKey], *, commit_each: bool = False
    ) -> list[tuple[SourceKey, str]]:
        """Rebuild several sources; return the ones that failed with the reason.

        Each source is rebuilt in a savepoint, so one that fails leaves the
        others alone. With ``commit_each`` every source is also committed on
        its own, which releases its locks at once: the queued task, the full
        rebuild and the CLI do this, so they never hold one source's lock
        while waiting for another's. The import pipeline cannot (its phase is
        one transaction) and runs while no queued rebuild touches its rows.
        """
        failures: list[tuple[SourceKey, str]] = []
        for source_type, source_id in keys:
            # An explicit savepoint rather than ``async with``: ending it must
            # leave the session free to begin another one straight away.
            savepoint = await session.begin_nested()
            try:
                await self.rebuild_source(session, source_type, source_id)
            except Exception as exc:  # one bad text must not stop the others  # noqa: BLE001
                if savepoint.is_active:
                    await savepoint.rollback()
                logger.warning("Could not rebuild links of %s %d: %s", source_type, source_id, exc)
                failures.append(((source_type, source_id), str(exc)))
            else:
                await savepoint.commit()
            if commit_each:
                await session.commit()
        return failures

    async def resolve_incoming(self, session: AsyncSession, target_type: str, target_id: int) -> int:
        """Point unresolved links that name this issue or wiki page at it; return how many."""
        if target_type == TARGET_ISSUE:
            row = (
                await session.execute(select(Issue.project_id, Issue.sequence_number).where(Issue.id == target_id))
            ).one_or_none()
            if row is None:
                return 0
            project_id, number = row
            await _lock_projects(session, [project_id])
            # The key part of target_ref may be a previous key of the project.
            stmt = (
                update(EntityLink)
                .where(
                    EntityLink.target_type == TARGET_ISSUE,
                    EntityLink.target_project_id == project_id,
                    func.split_part(EntityLink.target_ref, "-", 2) == str(number),
                    EntityLink.target_issue_id.is_(None),
                )
                .values(target_issue_id=target_id)
            )
        elif target_type == TARGET_WIKI_PAGE:
            page = (
                await session.execute(
                    select(Wiki.project_id, WikiPage.slug, WikiPage.deleted_at)
                    .join(Wiki, Wiki.id == WikiPage.wiki_id)
                    .where(WikiPage.id == target_id)
                )
            ).one_or_none()
            if page is None or page.deleted_at is not None:
                return 0
            await _lock_projects(session, [page.project_id])
            stmt = (
                update(EntityLink)
                .where(
                    EntityLink.target_type == TARGET_WIKI_PAGE,
                    EntityLink.target_project_id == page.project_id,
                    EntityLink.target_ref == page.slug,
                    EntityLink.target_wiki_page_id.is_(None),
                )
                .values(target_wiki_page_id=target_id)
            )
        else:
            return 0
        result = await session.execute(stmt.execution_options(synchronize_session=False))
        count = int(getattr(result, "rowcount", 0) or 0)
        if count:
            logger.debug("Resolved %d incoming link(s) to %s %d", count, target_type, target_id)
        return count

    async def _resolve_self(self, session: AsyncSession, source_type: str, source_id: int) -> None:
        if source_type == SOURCE_ISSUE:
            await self.resolve_incoming(session, TARGET_ISSUE, source_id)
        elif source_type == SOURCE_WIKI_PAGE:
            await self.resolve_incoming(session, TARGET_WIKI_PAGE, source_id)

    async def _load_source(self, session: AsyncSession, source_type: str, source_id: int) -> _Source | None:
        if source_type == SOURCE_ISSUE:
            row = (
                await session.execute(select(Issue.project_id, Issue.description).where(Issue.id == source_id))
            ).one_or_none()
            if row is None:
                return None
            return _Source(source_type, source_id, row.project_id, row.description or "", (ISSUE, source_id), "issue")
        if source_type == SOURCE_JOURNAL:
            journal = (
                await session.execute(
                    select(Journal.project_id, Journal.notes, Journal.issue_id, Journal.wiki_page_id).where(
                        Journal.id == source_id
                    )
                )
            ).one_or_none()
            if journal is None:
                return None
            if journal.issue_id is not None:
                owner: NodeKey = (ISSUE, journal.issue_id)
                scope = "issue"
                project_id = await session.scalar(select(Issue.project_id).where(Issue.id == journal.issue_id))
            else:
                owner = (WIKI_PAGE, journal.wiki_page_id)
                scope = "project"
                project_id = await session.scalar(
                    select(Wiki.project_id)
                    .join(WikiPage, WikiPage.wiki_id == Wiki.id)
                    .where(WikiPage.id == journal.wiki_page_id)
                )
            if project_id is None:
                return None
            return _Source(source_type, source_id, project_id, journal.notes or "", owner, scope)
        if source_type == SOURCE_WIKI_PAGE:
            page = (
                await session.execute(
                    select(WikiPage.deleted_at, Wiki.project_id)
                    .join(Wiki, Wiki.id == WikiPage.wiki_id)
                    .where(WikiPage.id == source_id)
                )
            ).one_or_none()
            if page is None or page.deleted_at is not None:
                return None
            text = await session.scalar(
                select(WikiContent.text)
                .where(WikiContent.page_id == source_id)
                .order_by(WikiContent.version.desc())
                .limit(1)
            )
            return _Source(source_type, source_id, page.project_id, text or "", (WIKI_PAGE, source_id), "project")
        raise ValueError(f"Unknown link source type: {source_type!r}")

    async def _resolve(self, session: AsyncSession, source: _Source, found: Sequence[FoundLink]) -> list[_Row]:
        """Turn what the parse found into rows, resolving each target that exists now."""
        rows: dict[tuple[str, str, int | None, str], _Row] = {}
        project_ids = await self._project_ids_by_key(session, _named_keys(found))

        written: set[tuple[str, str, str | None, tuple[str, str] | None]] = set()

        try:
            for link in found:
                _charge(written, link)
                if link.kind == "wiki":
                    for row in wiki_link_rows(link, source.project_id, project_ids):
                        _merge(rows, row)
                elif link.kind == "issue":
                    key = link.target.rpartition("-")[0]
                    project_id = project_ids.get(key)
                    if project_id is None:
                        # Not a project key (``UTF-8``, ``SHA-256``): not an issue reference.
                        continue
                    _merge(rows, _Row(KIND_MENTION, TARGET_ISSUE, project_id, link.target, _clip(link.label)))
                elif link.kind == "file":
                    _merge(
                        rows,
                        _Row(
                            KIND_ATTACHMENT_LINK,
                            TARGET_ATTACHMENT,
                            source.project_id,
                            link.target[:255],
                            _clip(link.label),
                        ),
                    )
                elif link.kind == "attachment":
                    _merge(rows, _Row(KIND_MENTION, TARGET_ATTACHMENT, None, link.target, _clip(link.label)))
        except _CapReachedError:
            logger.warning(
                "Link cap reached (%d): stopped storing links of %s %d",
                ENTITY_LINKS_MAX_PER_SOURCE,
                source.source_type,
                source.source_id,
            )

        result = list(rows.values())
        await self._resolve_wiki_targets(session, [r for r in result if r.target_type == TARGET_WIKI_PAGE])
        await self._resolve_issue_targets(session, [r for r in result if r.target_type == TARGET_ISSUE])
        await self._resolve_attachment_targets(
            session, source, [r for r in result if r.target_type == TARGET_ATTACHMENT]
        )
        return [r for r in result if _kept(r, source.owner)]

    async def _project_ids_by_key(self, session: AsyncSession, keys: set[str]) -> dict[str, int]:
        """The project each key names (a current key, else a retired one), by the key in upper case."""
        return {key: project.id for key, project in (await resolve_project_keys(session, keys)).items()}

    async def _resolve_wiki_targets(self, session: AsyncSession, rows: list[_Row]) -> None:
        by_project: dict[int, list[_Row]] = defaultdict(list)
        for row in rows:
            if row.target_project_id is not None:
                by_project[row.target_project_id].append(row)
        for project_id, project_rows in by_project.items():
            wiki_id = await session.scalar(select(Wiki.id).where(Wiki.project_id == project_id))
            if wiki_id is None:
                continue
            slugs = sorted({r.target_ref for r in project_rows})
            pages: dict[str, int] = {}
            for i in range(0, len(slugs), _RESOLVE_BATCH):
                batch = slugs[i : i + _RESOLVE_BATCH]
                for page_id, slug in await session.execute(
                    select(WikiPage.id, WikiPage.slug).where(
                        WikiPage.wiki_id == wiki_id, WikiPage.slug.in_(batch), WikiPage.deleted_at.is_(None)
                    )
                ):
                    pages[slug] = page_id  # noqa: PERF403
                # A renamed page is still reached under its old slug, as on the page.
                missing = [s for s in batch if s not in pages]
                if missing:
                    for old, page_id in await session.execute(
                        select(WikiRedirect.title_from, WikiPage.id)
                        .join(
                            WikiPage,
                            and_(WikiPage.wiki_id == WikiRedirect.wiki_id, WikiPage.slug == WikiRedirect.redirected_to),
                        )
                        .where(
                            WikiRedirect.wiki_id == wiki_id,
                            WikiRedirect.title_from.in_(missing),
                            WikiPage.deleted_at.is_(None),
                        )
                    ):
                        pages[old] = page_id  # noqa: PERF403
            for row in project_rows:
                row.target_wiki_page_id = pages.get(row.target_ref)

    async def _resolve_issue_targets(self, session: AsyncSession, rows: list[_Row]) -> None:
        ids = await resolve_issue_keys(session, {r.target_ref for r in rows})
        for row in rows:
            row.target_issue_id = ids.get(row.target_ref)

    async def _resolve_attachment_targets(self, session: AsyncSession, source: _Source, rows: list[_Row]) -> None:
        by_id = [r for r in rows if r.kind == KIND_MENTION]
        if by_id:
            wanted = {int(r.target_ref) for r in by_id}
            existing = set(
                (await session.execute(select(Attachment.id).where(Attachment.id.in_(wanted)))).scalars().all()
            )
            for row in by_id:
                if int(row.target_ref) in existing:
                    row.target_attachment_id = int(row.target_ref)

        by_name = [r for r in rows if r.kind == KIND_ATTACHMENT_LINK]
        if not by_name:
            return
        names = sorted({r.target_ref for r in by_name})
        if source.file_scope == "issue":
            _, issue_id = source.owner
            journal_ids = select(Journal.id).where(Journal.issue_id == issue_id)
            scope = or_(
                and_(Attachment.container_type == "Issue", Attachment.container_id == issue_id),
                and_(Attachment.container_type == "Journal", Attachment.container_id.in_(journal_ids)),
            )
        else:
            # Wiki pages resolve a filename among the project's issue and wiki-page files.
            issue_ids = select(Issue.id).where(Issue.project_id == source.project_id)
            page_ids = (
                select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == source.project_id)
            )
            scope = or_(
                and_(Attachment.container_type == "Issue", Attachment.container_id.in_(issue_ids)),
                and_(Attachment.container_type == "WikiPage", Attachment.container_id.in_(page_ids)),
            )
        files: dict[str, int] = {}
        for attachment_id, filename in await session.execute(
            select(Attachment.id, Attachment.filename)
            .where(scope, Attachment.filename.in_(names))
            .order_by(Attachment.created_at.asc(), Attachment.id.asc())
        ):
            files[filename] = attachment_id  # the newest wins, as when rendering  # noqa: PERF403
        for row in by_name:
            row.target_attachment_id = files.get(row.target_ref)

    # -- reading ------------------------------------------------------------

    async def get_links(  # noqa: PLR0913 - one keyword per read option
        self,
        session: AsyncSession,
        user: User,
        root: NodeKey,
        *,
        direction: str = "both",
        depth: int = 1,
        kinds: Iterable[str] | None = None,
        limit: int = ENTITY_LINKS_DEFAULT_LIMIT,
        default_kinds: frozenset[str] = DEFAULT_KINDS,
        count_attachments: bool = False,
        reader: _Reader | None = None,
        suggestions: bool = False,
        window: TimeWindow | None = None,
    ) -> LinkGraph:
        """Return the neighbours of *root* that *user* may see.

        *root* is an issue, a wiki page, a decision or a hub (``entity_link_nodes``: a tag,
        metadata value, version, sprint or user). The caller has already
        checked that *user* may see it.

        - ``direction``: ``out`` (what *root* links to, plus all its relations,
          its parent, children, attachments, commits, pull requests and hubs),
          ``in`` (what points at *root*: text links to it, relations stored
          towards it and the symmetric ones, its parent and its children; for
          a hub, its members) or ``both``. ``in`` and ``out`` together give
          the neighbours of ``both``.
        - ``depth``: 1, or 2 to expand the issue and wiki-page neighbours once
          more (at most ``ENTITY_LINKS_MAX_EXPANDED`` of them); 3 only from a
          hub root, so version -> issues -> tags -> pages is one read. A link met from
          both of its ends is listed once, as first met. A hub neighbour is
          expanded only when its edge kind is in *kinds*; otherwise it is a
          leaf with its ``degree``.
        - ``kinds``: only these edge kinds (``ALL_KINDS``); *default_kinds*
          when None. A hub root always lists its members, whatever *kinds*.
          ``similar`` (suggested links of the default embedding model) is
          read only when named here or in *default_kinds*.
        - ``limit``: at most this many neighbour nodes besides *root*
          (capped at ``ENTITY_LINKS_MAX_LIMIT``); ``truncated`` says when
          more were left out.
        - ``count_attachments``: give each issue and wiki page node the number
          of files attached to it.
        - ``reader``: a ``_Reader`` to share between several reads by the same
          user (its visibility answers are cached).
        - ``suggestions``: also keep the ``mentions`` edges below their
          project's confidence threshold (``suggested: true``); the ``similar``
          suggestions follow *kinds* as above.
        - ``window``: give every edge its time (``at``) and keep, at every
          hop, only the edges inside the window (``entity_link_time``); with
          ``as_of``, issue nodes report their status then. None: no times.
        """
        wanted, explicit = _check_read(direction, depth, kinds, default_kinds, hub_root=root[0] in HUB_TYPES)
        if root[0] in HUB_TYPES:
            wanted |= member_kinds(root[0], wanted)
        limit = max(1, min(limit, ENTITY_LINKS_MAX_LIMIT))

        reader = reader or _Reader(session, user)
        clock = _clock(session, window, reader)
        wanted = _kinds_in(wanted, window)
        reader.hubs.kinds = wanted
        model_id = None
        if KIND_SIMILAR in wanted:
            from specivo.services.link_suggestion_service import default_model_id

            model_id = await default_model_id(session)
        walk = _Walk(root, limit)
        frontier: list[NodeKey] = [root]
        for hop in range(depth):
            raw: list[_RawEdge] = []
            for node in frontier:
                raw.extend(
                    await self._raw_edges(
                        session, node, direction, wanted, hubs=reader.hubs, cap=limit + 1, model_id=model_id
                    )
                )
            raw.extend(await reader.batched_edges(frontier, direction, wanted, limit + 1))
            if not suggestions:
                raw = [e for e in raw if not e.suggested or e.kind == KIND_SIMILAR]
            next_frontier = walk.take(await _in_window(clock, await reader.filter(raw)), hop, explicit)
            # The last frontier is never expanded, so capping it would leave nothing out.
            if hop < depth - 1 and len(next_frontier) > ENTITY_LINKS_MAX_EXPANDED:
                next_frontier = next_frontier[:ENTITY_LINKS_MAX_EXPANDED]
                walk.graph.truncated = True
            frontier = next_frontier
        await reader.describe(walk.graph, root, walk.order, count_attachments=count_attachments)
        walk.graph.truncated |= reader.hubs.capped
        await _finish(clock, walk.graph)
        return walk.graph

    async def get_project_graph(
        self,
        session: AsyncSession,
        user: User,
        project_id: int,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = ENTITY_LINKS_DEFAULT_LIMIT,
        default_kinds: frozenset[str] = ALL_KINDS,
        window: TimeWindow | None = None,
    ) -> LinkGraph:
        """Return the links between the most linked issues and wiki pages of a project that *user* may see.

        The caller has already checked that *user* may reach the project. The
        graph has no root: it starts from at most ``ENTITY_LINKS_MAX_EXPANDED``
        seeds, the visible issues and live pages of the project with the most
        text links, relations and parent/child links, and reads each seed's
        outgoing edges (``direction="out"`` of :meth:`get_links`: its text
        links, all its relations, parent, children, attachments, commits,
        pull requests and hubs, as *kinds* asks; ``similar`` suggestions only
        when *kinds* names it, from either end). When *kinds* asks for edges
        that the ranking does not count (attachments, commits, pull requests,
        hubs), the most recently updated items fill the free seed places.

        Every edge goes through the same reader filter as :meth:`get_links`:
        a hidden neighbour is left out with its edge, and hub neighbours are
        leaves with their ``degree`` (they are never expanded here). Edges have
        no ``direction``. ``limit`` caps the nodes, seeds included;
        ``truncated`` says when more were left out. ``window`` works as in
        :meth:`get_links`; the seeds are then ranked by the links inside it.
        """
        wanted, _explicit = _check_read("out", 1, kinds, default_kinds)
        limit = max(1, min(limit, ENTITY_LINKS_MAX_LIMIT))
        reader = _Reader(session, user)
        clock = _clock(session, window, reader)
        wanted = _kinds_in(wanted, window)
        reader.hubs.kinds = wanted
        seeds = await self._project_seeds(
            session, reader, project_id, wanted, min(limit, ENTITY_LINKS_MAX_EXPANDED), window or TimeWindow()
        )

        # A root that is never a node: every seed and neighbour is listed in ``nodes``.
        no_root: NodeKey = ("project", project_id)
        walk = _Walk(no_root, limit)
        walk.seen_nodes.update(seeds)
        walk.order.extend(seeds)
        model_id = None
        if KIND_SIMILAR in wanted:
            from specivo.services.link_suggestion_service import default_model_id

            model_id = await default_model_id(session)
        raw: list[_RawEdge] = []
        for seed in seeds:
            raw.extend(
                await self._raw_edges(session, seed, "out", wanted, hubs=reader.hubs, cap=limit + 1, model_id=model_id)
            )
        raw.extend(await reader.batched_edges(seeds, "out", wanted, limit + 1))
        walk.take(await _in_window(clock, await reader.filter(raw)), 1, frozenset())
        # A batched read (people, decisions) that stopped at its cap: some seeds lost edges.
        walk.graph.truncated |= reader.hubs.capped
        # A seed none of whose links the reader may see is left out: the graph shows links, not a list.
        linked = {end for edge, _adjacent in walk.graph.raw_edges for end in (edge.source, edge.target)}
        await reader.describe(walk.graph, no_root, [node for node in walk.order if node in linked])
        await _finish(clock, walk.graph)
        return walk.graph

    async def _project_seeds(
        self,
        session: AsyncSession,
        reader: _Reader,
        project_id: int,
        wanted: frozenset[str],
        count: int,
        window: TimeWindow,
    ) -> list[NodeKey]:
        """The *count* most linked issues and live wiki pages of the project that the reader may see.

        Only links between two items of the project that the reader may see
        are counted, so what the reader may not see (a private issue, another
        project, a comment) never decides which items are picked. The seeds
        come back sorted by type and id, not by their score. With a *window*,
        only text links and relations made inside it count, and only items
        that existed at its ``as_of``.
        """
        from specivo.services.issue_module_clause import module_visible_issues_clause

        visible = await module_visible_issues_clause(session, reader.user)
        issue_query = select(Issue.id).where(Issue.project_id == project_id, window.created_clause(Issue.created_at))
        if visible is not None:
            issue_query = issue_query.where(visible)
        issue_ids = issue_query.scalar_subquery()
        page_query = (
            select(WikiPage.id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(
                Wiki.project_id == project_id,
                WikiPage.deleted_at.is_(None),
                window.created_clause(WikiPage.created_at),
            )
        )
        if not await reader.hubs.wiki_readable(project_id):
            page_query = page_query.where(false())
        page_ids = page_query.scalar_subquery()

        issue_parts: list[Any] = []
        page_parts: list[Any] = []
        text_kinds = wanted & STORED_LINK_KINDS
        if text_kinds:
            # A text link counts for both of its ends when both are visible items of the project.
            both_ends = and_(
                EntityLink.kind.in_(text_kinds),
                window.clause(EntityLink.created_at),
                or_(EntityLink.source_issue_id.in_(issue_ids), EntityLink.source_wiki_page_id.in_(page_ids)),
                or_(EntityLink.target_issue_id.in_(issue_ids), EntityLink.target_wiki_page_id.in_(page_ids)),
            )
            for column, parts in (
                (EntityLink.source_issue_id, issue_parts),
                (EntityLink.target_issue_id, issue_parts),
                (EntityLink.source_wiki_page_id, page_parts),
                (EntityLink.target_wiki_page_id, page_parts),
            ):
                parts.append(select(column.label("id")).where(both_ends, column.is_not(None)))
        if KIND_RELATION in wanted:
            both_issues = and_(
                IssueRelation.issue_from_id.in_(issue_ids),
                IssueRelation.issue_to_id.in_(issue_ids),
                window.clause(IssueRelation.created_at),
            )
            for column in (IssueRelation.issue_from_id, IssueRelation.issue_to_id):
                issue_parts.append(select(column.label("id")).where(both_issues))  # noqa: PERF401
        if wanted & {KIND_PARENT, KIND_CHILD}:
            for model, ids, parts in ((Issue, issue_ids, issue_parts), (WikiPage, page_ids, page_parts)):
                parts.append(select(model.parent_id.label("id")).where(model.id.in_(ids), model.parent_id.in_(ids)))
                parts.append(select(model.id.label("id")).where(model.id.in_(ids), model.parent_id.in_(ids)))

        ranked: list[tuple[int, NodeKey]] = []
        for node_type, parts in ((ISSUE, issue_parts), (WIKI_PAGE, page_parts)):
            if not parts:
                continue
            union = parts[0].union_all(*parts[1:]).subquery()
            rows = await session.execute(
                select(union.c.id, func.count().label("score"))
                .group_by(union.c.id)
                .order_by(func.count().desc(), union.c.id)
                .limit(count)
            )
            ranked.extend((score, (node_type, item_id)) for item_id, score in rows)
        ranked.sort(key=lambda pair: (-pair[0], pair[1][0], pair[1][1]))
        nodes = [node for _score, node in ranked][:count]

        if len(nodes) < count and wanted - STORED_LINK_KINDS - {KIND_RELATION, KIND_PARENT, KIND_CHILD, KIND_SIMILAR}:
            room = count - len(nodes)
            taken = set(nodes)
            recent_issues = await session.execute(
                select(Issue.id)
                .where(Issue.id.in_(issue_ids))
                .order_by(Issue.updated_at.desc(), Issue.id.desc())
                .limit(room)
            )
            recent_pages = await session.execute(
                select(WikiPage.id).where(WikiPage.id.in_(page_ids)).order_by(WikiPage.id.desc()).limit(room)
            )
            recent: list[NodeKey] = [(ISSUE, i) for i in recent_issues.scalars()]
            recent += [(WIKI_PAGE, p) for p in recent_pages.scalars()]
            for node in recent:
                if len(nodes) >= count:
                    break
                if node not in taken:
                    nodes.append(node)
                    taken.add(node)

        # The reader's own checks still decide (the same ones as every edge's ends).
        await reader.load(nodes)
        return sorted(node for node in nodes if reader.visible(node))

    async def _raw_edges(
        self,
        session: AsyncSession,
        node: NodeKey,
        direction: str,
        kinds: frozenset[str],
        *,
        hubs: HubReader | None = None,
        cap: int = ENTITY_LINKS_MAX_LIMIT + 1,
        model_id: int | None = None,
    ) -> list[_RawEdge]:
        if node[0] in HUB_TYPES:
            # A hub's members point at it; *hubs* lists only those the reader may see.
            if direction == "out" or hubs is None:
                return []
            return await hubs.member_edges(node, kinds, cap)
        if node[0] in (DECISION, MEETING):
            # Their edges are all read in batches (``entity_link_decisions``, ``entity_link_meetings``).
            return []
        edges: list[_RawEdge] = []
        if KIND_SIMILAR in kinds and model_id is not None:
            # A suggestion has no direction: it is read from either end, whatever *direction*.
            edges.extend(await _similar_edges(session, node, model_id))
        text_kinds = kinds & STORED_LINK_KINDS
        if text_kinds and direction in ("out", "both"):
            edges.extend(await self._text_edges_out(session, node, text_kinds))
        if text_kinds and direction in ("in", "both"):
            edges.extend(await self._text_edges_in(session, node, text_kinds))
        if direction == "in":
            edges.extend(await self._structured_edges_in(session, node, kinds))
            return edges
        if node[0] == ISSUE:
            edges.extend(await self._issue_edges_out(session, node, kinds))
        elif node[0] == WIKI_PAGE:
            edges.extend(await _hierarchy_edges(session, WikiPage, node, kinds))
            edges.extend(await _attachment_edges(session, "WikiPage", node, kinds))
            edges.extend(await item_hub_edges(session, node, kinds))
        return edges

    @staticmethod
    async def _issue_edges_out(session: AsyncSession, node: NodeKey, kinds: frozenset[str]) -> list[_RawEdge]:
        """An issue's relations, parent, children, attachments, commits, pull requests and hubs, in that order."""
        edges: list[_RawEdge] = []
        if KIND_RELATION in kinds:
            edges.extend(await _relation_edges(session, node))
        edges.extend(await _hierarchy_edges(session, Issue, node, kinds))
        edges.extend(await _attachment_edges(session, "Issue", node, kinds))
        if KIND_COMMIT in kinds or KIND_PULL_REQUEST in kinds:
            from specivo.models.repository import IssueCommitLink, IssuePullRequestLink

            if KIND_COMMIT in kinds:
                stmt = (
                    select(IssueCommitLink.commit_id)
                    .where(IssueCommitLink.issue_id == node[1])
                    .order_by(IssueCommitLink.commit_id)
                )
                edges.extend(
                    _RawEdge(node, (COMMIT, commit_id), KIND_COMMIT)
                    for commit_id in (await session.execute(stmt)).scalars()
                )
            if KIND_PULL_REQUEST in kinds:
                stmt = (
                    select(IssuePullRequestLink.pull_request_id)
                    .where(IssuePullRequestLink.issue_id == node[1])
                    .order_by(IssuePullRequestLink.pull_request_id)
                )
                edges.extend(
                    _RawEdge(node, (PULL_REQUEST, pr_id), KIND_PULL_REQUEST)
                    for pr_id in (await session.execute(stmt)).scalars()
                )
        linked = {e.target for e in edges if e.kind == KIND_COMMIT}
        edges.extend(await item_hub_edges(session, node, kinds, linked_commits=linked))
        return edges

    async def _structured_edges_in(self, session: AsyncSession, node: NodeKey, kinds: frozenset[str]) -> list[_RawEdge]:
        """Relations, parent and children of *node*, each drawn as pointing at *node*.

        A relation points at the issue it is stored towards (``A blocks B``
        points at B); a ``relates`` relation has no direction and points at
        both ends. The parent and the children are drawn from the other end:
        the parent with its ``child`` edge, each child with its ``parent`` edge.
        Attachments, commits and pull requests belong to *node* and only go out.
        """
        node_type, node_id = node
        model: type[Issue] | type[WikiPage]
        if node_type == ISSUE:
            model = Issue
        elif node_type == WIKI_PAGE:
            model = WikiPage
        else:
            return []
        edges: list[_RawEdge] = []
        if node_type == ISSUE and KIND_RELATION in kinds:
            from specivo.services.relation_service import RELATION_TYPES

            symmetric = [name for name, info in RELATION_TYPES.items() if info["sym"] == name]
            for rel in (
                await session.execute(
                    select(IssueRelation)
                    .where(
                        or_(
                            IssueRelation.issue_to_id == node_id,
                            (IssueRelation.issue_from_id == node_id) & IssueRelation.relation_type.in_(symmetric),
                        )
                    )
                    .order_by(IssueRelation.id)
                )
            ).scalars():
                other = rel.issue_from_id if rel.issue_to_id == node_id else rel.issue_to_id
                edges.append(
                    _RawEdge(
                        (ISSUE, other),
                        node,
                        KIND_RELATION,
                        relation_type=rel.relation_type,
                        identity=(KIND_RELATION, rel.id),
                    )
                )
        if KIND_CHILD in kinds:
            parent_id = await session.scalar(select(model.parent_id).where(model.id == node_id))
            if parent_id is not None:
                edges.append(_hierarchy_edge(node_type, node_id, parent_id, from_child=False))
        if KIND_PARENT in kinds:
            for child_id in (
                await session.execute(select(model.id).where(model.parent_id == node_id).order_by(model.id))
            ).scalars():
                edges.append(_hierarchy_edge(node_type, child_id, node_id, from_child=True))  # noqa: PERF401
        return edges

    async def _text_edges_out(
        self, session: AsyncSession, node: NodeKey, kinds: frozenset[str], link_id: int | None = None
    ) -> list[_RawEdge]:
        """The text links written in *node* (its own text and its comments) of *kinds*; only *link_id* when given."""
        node_type, node_id = node
        if node_type == ISSUE:
            own = EntityLink.source_issue_id == node_id
            journals = select(Journal.id).where(Journal.issue_id == node_id)
        elif node_type == WIKI_PAGE:
            own = EntityLink.source_wiki_page_id == node_id
            journals = select(Journal.id).where(Journal.wiki_page_id == node_id)
        else:
            return []
        stmt = select(EntityLink).where(
            or_(own, EntityLink.source_journal_id.in_(journals)), EntityLink.kind.in_(kinds)
        )
        if link_id is not None:
            stmt = stmt.where(EntityLink.id == link_id)
        rows = await session.execute(stmt.order_by(EntityLink.id))
        edges = []
        for link in rows.scalars():
            target = _target_node(link)
            edges.append(
                _RawEdge(
                    node,
                    target,
                    link.kind,
                    label=link_label(link),
                    via_journal_id=link.source_journal_id,
                    broken_ref=None if target is not None else _broken_ref(link),
                    broken_project_id=link.target_project_id,
                    broken_target_type=link.target_type,
                    identity=("text", link.id),
                    unless_wiki_of=link.prefix_project_id,
                )
            )
        return edges

    async def _text_edges_in(self, session: AsyncSession, node: NodeKey, kinds: frozenset[str]) -> list[_RawEdge]:
        node_type, node_id = node
        column = {ISSUE: EntityLink.target_issue_id, WIKI_PAGE: EntityLink.target_wiki_page_id}.get(node_type)
        if column is None:
            return []
        rows = (
            await session.execute(
                select(EntityLink, Journal.issue_id, Journal.wiki_page_id)
                .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
                .where(column == node_id, EntityLink.kind.in_(kinds))
                .order_by(EntityLink.id)
            )
        ).all()
        edges = []
        for link, journal_issue_id, journal_page_id in rows:
            if link.source_issue_id is not None:
                source: NodeKey = (ISSUE, link.source_issue_id)
            elif link.source_wiki_page_id is not None:
                source = (WIKI_PAGE, link.source_wiki_page_id)
            elif journal_issue_id is not None:
                source = (ISSUE, journal_issue_id)
            elif journal_page_id is not None:
                source = (WIKI_PAGE, journal_page_id)
            else:
                continue
            if source == node:
                continue
            edges.append(
                _RawEdge(
                    source,
                    node,
                    link.kind,
                    label=link_label(link),
                    via_journal_id=link.source_journal_id,
                    identity=("text", link.id),
                    unless_wiki_of=link.prefix_project_id,
                )
            )
        return edges

    # -- wiki graph (GET /projects/{key}/wiki/graph/) -------------------------

    async def get_wiki_graph(
        self, session: AsyncSession, wiki_id: int, reader: User
    ) -> dict[str, list[dict[str, Any]]]:
        """Return ``[[...]]`` links between the live pages of a wiki as ``{"nodes": [...], "edges": [...]}``.

        A link to a page that does not exist, or is in the trash, is broken.
        ``[[KEY:Page]]`` links into another project's wiki are not part of
        this wiki's graph (``get_links`` shows them, to readers of that wiki);
        their own-wiki reading is, for a *reader* who may not read ``KEY``'s
        wiki, who sees that title on the page.
        """
        pages = (
            await session.execute(
                select(WikiPage.id, WikiPage.slug, WikiPage.title).where(
                    WikiPage.wiki_id == wiki_id, WikiPage.deleted_at.is_(None)
                )
            )
        ).all()
        nodes = [{"id": r.id, "slug": r.slug, "title": r.title} for r in pages]
        live = {r.id for r in pages}
        rows = (
            await session.execute(
                select(
                    EntityLink.source_wiki_page_id,
                    EntityLink.target_wiki_page_id,
                    EntityLink.target_ref,
                    EntityLink.display_text,
                    EntityLink.prefix_project_id,
                )
                .where(
                    EntityLink.source_wiki_page_id.in_(live),
                    EntityLink.kind == KIND_WIKI_LINK,
                    EntityLink.target_project_id == select(Wiki.project_id).where(Wiki.id == wiki_id).scalar_subquery(),
                )
                .order_by(EntityLink.id)
            )
        ).all()
        # The own-wiki reading of [[KEY:Page]] is left out for a reader of KEY's wiki (they see the cross link).
        from specivo.services.wiki_read_rule import readable_wiki_projects

        prefixes = {r.prefix_project_id for r in rows if r.prefix_project_id is not None}
        readable = await readable_wiki_projects(session, reader, prefixes)
        edges = []
        for source_id, target_id, slug, label, prefix_id in rows:
            if prefix_id in readable:
                continue
            target = target_id if target_id in live else None
            edges.append(
                {
                    "source_page_id": source_id,
                    "target_page_id": target,
                    "target_slug": slug,
                    "display_text": label,
                    "is_broken": target is None,
                }
            )
        return {"nodes": nodes, "edges": edges}


def _named_keys(found: Sequence[FoundLink]) -> set[str]:
    """The project keys the links of a parse name: wiki link keys and prefixes, issue key prefixes."""
    keys = {link.project_key for link in found if link.project_key}
    keys |= {link.prefixed[0] for link in found if link.prefixed}
    return keys | {link.target.rpartition("-")[0] for link in found if link.kind == "issue"}


def _charge(written: set[tuple[str, str, str | None, tuple[str, str] | None]], link: FoundLink) -> None:
    """Count *link* against the per-source cap; raise ``_CapReachedError`` once it is full.

    The cap counts the distinct links as written, not the rows they make: a
    ``[[KEY:Page]]`` makes two rows when a project has the key and one or
    none when not, and an issue ref naming no project makes none, so counting
    rows would tell which keys exist.
    """
    token = (link.kind, link.target, link.project_key, link.prefixed)
    if token not in written:
        if len(written) >= ENTITY_LINKS_MAX_PER_SOURCE:
            raise _CapReachedError
        written.add(token)


def _merge(rows: dict[tuple[str, str, int | None, str], _Row], row: _Row) -> None:
    """Add *row*, or fold it into the row already stored for its target.

    The first row keeps its place and label, whichever keys the texts name,
    so which of two colliding ``[[KEY:Page]]`` readings is kept never depends
    on whether a project has the key. Only a plain link replaces a ``Word:``
    reading (it is shown to everyone, and stored even when broken). Two
    ``Word:`` readings naming different projects, or one naming none, keep no
    project: the row is then shown to every reader, as a text naming an
    unknown key would be.
    """
    old = rows.get(row.key)
    if old is None:
        rows[row.key] = row
    elif not row.only_if_resolved:
        if old.only_if_resolved:
            rows[row.key] = row  # [[Nope Page]] after [[NOPE:Page]]: the plain link is kept, broken or not
    elif old.only_if_resolved and old.prefix_project_id != row.prefix_project_id:
        old.prefix_project_id = None


def _kept(row: _Row, owner: NodeKey) -> bool:
    """Whether a resolved row is stored: not a text naming its own issue or page, nor a broken ``Word:`` title."""
    kind, owner_id = owner
    if (kind == ISSUE and row.target_issue_id == owner_id) or (
        kind == WIKI_PAGE and row.target_wiki_page_id == owner_id
    ):
        return False
    return not (row.only_if_resolved and row.target_wiki_page_id is None)


def _check_read(
    direction: str,
    depth: int,
    kinds: Iterable[str] | None,
    default_kinds: frozenset[str],
    *,
    hub_root: bool = False,
) -> tuple[frozenset[str], frozenset[str]]:
    """Validate a read; return the kinds to read and those asked for explicitly (which expand hubs).

    A hub root (tag, component, metadata, version, sprint, user) may read
    three hops deep; an issue or wiki page at most two.
    """
    if direction not in DIRECTIONS:
        raise ValueError(f"direction must be one of {', '.join(DIRECTIONS)}")
    if depth == ENTITY_LINKS_HUB_MAX_DEPTH and not hub_root:
        raise ValueError(
            f"depth={ENTITY_LINKS_HUB_MAX_DEPTH} is only for a tag, component, metadata, version, sprint or user root"
        )
    if depth not in range(1, ENTITY_LINKS_HUB_MAX_DEPTH + 1):
        raise ValueError(f"depth must be 1 or 2 (up to {ENTITY_LINKS_HUB_MAX_DEPTH} from a hub root)")
    explicit = frozenset() if kinds is None else frozenset(kinds)
    wanted = explicit or default_kinds
    unknown = wanted - ALL_KINDS
    if unknown:
        raise ValueError(f"Unknown link kind(s): {', '.join(sorted(unknown))}")
    return wanted, explicit


class _Walk:
    """The nodes and edges a breadth-first read has taken so far, within its node limit."""

    def __init__(self, root: NodeKey, limit: int) -> None:
        self.root = root
        self.limit = limit
        self.graph = LinkGraph()
        self.seen_nodes: set[NodeKey] = {root}
        self.seen_edges: set[tuple[Any, ...]] = set()
        self.order: list[NodeKey] = [root]

    def take(self, edges: list[_RawEdge], hop: int, explicit: frozenset[str]) -> list[NodeKey]:
        """Add the new nodes and edges of one hop; return the nodes to expand on the next."""
        next_frontier: list[NodeKey] = []
        for edge in edges:
            for endpoint in (edge.source, edge.target):
                if endpoint is None or endpoint in self.seen_nodes:
                    continue
                if len(self.seen_nodes) - 1 >= self.limit:
                    self.graph.truncated = True
                    break
                self.seen_nodes.add(endpoint)
                self.order.append(endpoint)
                if _expands(endpoint, explicit):
                    next_frontier.append(endpoint)
            if (
                (edge.source is None or edge.source in self.seen_nodes)
                and (edge.target is None or edge.target in self.seen_nodes)
                and _first_sighting(self.seen_edges, edge)
            ):
                self.graph.raw_edges.append((edge, hop == 0 and self.root in (edge.source, edge.target)))
        return next_frontier


def _expands(node: NodeKey, explicit: frozenset[str]) -> bool:
    """Whether a neighbour is read again on the next hop: issues and pages, and hubs whose kind was asked for."""
    if node[0] in EXPANDING_TYPES:
        return True
    return node[0] in HUB_TYPES and bool(HUB_KINDS_OF[node[0]] & explicit)


def _clock(session: AsyncSession, window: TimeWindow | None, reader: _Reader) -> EdgeClock | None:
    """The edge clock of a read with a *window* (``entity_link_time``); None for a read without times.

    Also hands the window to the reader's hub members, so that ``as_of`` reads no member created later.
    """
    if window is None:
        return None
    from specivo.services.entity_link_time import EdgeClock

    reader.hubs.window = window
    return EdgeClock(session, window, reader.user)


def _kinds_in(wanted: frozenset[str], window: TimeWindow | None) -> frozenset[str]:
    """The kinds a read with *window* reads: never suggestions ``as_of`` a time (they are no link that existed)."""
    return wanted - {KIND_SIMILAR} if window is not None and window.as_of is not None else wanted


async def _finish(clock: EdgeClock | None, graph: LinkGraph) -> None:
    """The window and the statuses ``as_of`` of a read with a window (``EdgeClock.finish``)."""
    if clock is not None:
        await clock.finish(graph)


async def _in_window(clock: EdgeClock | None, edges: list[_RawEdge]) -> list[_RawEdge]:
    """*edges* (filtered for the reader) stamped with their time and cut to the window, when the read has one."""
    return edges if clock is None else await clock.keep(edges)


class _CapReachedError(Exception):
    """Raised inside ``_resolve`` when a source holds more links than are stored."""


# ---------------------------------------------------------------------------
# Read model
# ---------------------------------------------------------------------------


def _first_sighting(seen: set[tuple[Any, ...]], edge: _RawEdge) -> bool:
    """Whether *edge* is met for the first time; the far end of an edge reads it again on the next hop."""
    if edge.identity is None:
        return True
    if edge.identity in seen:
        return False
    seen.add(edge.identity)
    return True


def link_label(link: EntityLink) -> str | None:
    """The label of a stored link's edge: the text as written, or a typed link's type."""
    return link.link_type if link.kind == KIND_TYPED_LINK else link.display_text


async def _similar_edges(session: AsyncSession, node: NodeKey, model_id: int) -> list[_RawEdge]:
    """The open suggested links of an issue or page, labelled with their score; the reader filters them."""
    if node[0] not in (ISSUE, WIKI_PAGE):
        return []
    from specivo.services.link_suggestion_service import pending_suggestions

    return [
        _RawEdge(
            node,
            suggestion.other,
            KIND_SIMILAR,
            label=f"{suggestion.score:.3f}",
            identity=(KIND_SIMILAR, suggestion.id),
            suggested=True,
        )
        for suggestion in await pending_suggestions(session, (node[0], int(node[1])), model_id)
    ]


async def _relation_edges(session: AsyncSession, node: NodeKey) -> list[_RawEdge]:
    """The issue's relations, each labelled as seen from the issue."""
    from specivo.services.relation_service import RELATION_TYPES

    node_id = node[1]
    rows = await session.execute(
        select(IssueRelation)
        .where(or_(IssueRelation.issue_from_id == node_id, IssueRelation.issue_to_id == node_id))
        .order_by(IssueRelation.id)
    )
    edges: list[_RawEdge] = []
    for rel in rows.scalars():
        label: str | None
        if rel.issue_from_id == node_id:
            other, label = rel.issue_to_id, rel.relation_type
        else:
            other, label = rel.issue_from_id, RELATION_TYPES[rel.relation_type]["sym"]
        edges.append(
            _RawEdge(node, (ISSUE, other), KIND_RELATION, relation_type=label, identity=(KIND_RELATION, rel.id))
        )
    return edges


async def _hierarchy_edges(
    session: AsyncSession, model: type[Issue] | type[WikiPage], node: NodeKey, kinds: frozenset[str]
) -> list[_RawEdge]:
    """The parent, then the children, of an issue or a wiki page (*model*), as *kinds* asks."""
    node_type, node_id = node
    edges: list[_RawEdge] = []
    if KIND_PARENT in kinds:
        parent_id = await session.scalar(select(model.parent_id).where(model.id == node_id))
        if parent_id is not None:
            edges.append(_hierarchy_edge(node_type, node_id, parent_id, from_child=True))
    if KIND_CHILD in kinds:
        children = (
            await session.execute(select(model.id).where(model.parent_id == node_id).order_by(model.id))
        ).scalars()
        edges.extend(_hierarchy_edge(node_type, child_id, node_id, from_child=False) for child_id in children)
    return edges


async def _attachment_edges(
    session: AsyncSession, container_type: str, node: NodeKey, kinds: frozenset[str]
) -> list[_RawEdge]:
    """The attachments of the issue or page, when *kinds* asks for them."""
    if KIND_ATTACHMENT not in kinds:
        return []
    stmt = (
        select(Attachment.id)
        .where(Attachment.container_type == container_type, Attachment.container_id == node[1])
        .order_by(Attachment.id)
    )
    return [
        _RawEdge(node, (ATTACHMENT, attachment_id), KIND_ATTACHMENT)
        for attachment_id in (await session.execute(stmt)).scalars()
    ]


def _hierarchy_edge(node_type: str, child_id: int, parent_id: int, *, from_child: bool) -> _RawEdge:
    """The parent/child edge between two issues or two pages, read from the child (``parent``) or the parent."""
    child, parent = (node_type, child_id), (node_type, parent_id)
    identity = ("hierarchy", node_type, child_id, parent_id)
    if from_child:
        return _RawEdge(child, parent, KIND_PARENT, identity=identity)
    return _RawEdge(parent, child, KIND_CHILD, identity=identity)


def _target_node(link: EntityLink) -> NodeKey | None:
    if link.target_issue_id is not None:
        return (ISSUE, link.target_issue_id)
    if link.target_wiki_page_id is not None:
        return (WIKI_PAGE, link.target_wiki_page_id)
    if link.target_attachment_id is not None:
        return (ATTACHMENT, link.target_attachment_id)
    return None


def _broken_ref(link: EntityLink) -> str:
    if link.target_type == TARGET_ISSUE:
        return link.target_ref
    if link.target_type == TARGET_ATTACHMENT:
        file_link = link.kind == KIND_ATTACHMENT_LINK
        return f"file:{link.target_ref}" if file_link else item_ref(ATTACHMENT, None, link.target_ref)
    # A placeholder, not a ref: the key is filled in when the edge is shown.
    return f"wiki:{{project}}/{link.target_ref}"


class _Reader:
    """Decides what one reader may see, in batches, and describes the nodes."""

    def __init__(self, session: AsyncSession, user: User) -> None:
        self.session = session
        self.user = user
        # Item type -> item id -> whether the reader may see it (``entity_link_types`` decides).
        self._visible: dict[str, dict[Any, bool]] = {name: {} for name in ITEM_TYPES}
        self._journals: dict[int, bool] = {}
        self._issue_projects: set[int] = set()
        self._wiki_projects: set[int] = set()
        self._scopes_loaded: set[int] = set()
        # Item node -> its display data (None: gone), described once per reader.
        self._described: dict[NodeKey, LinkNode | None] = {}
        self.hubs = HubReader(session, user)
        self.decisions = DecisionEdges(self.hubs)
        self.meetings = MeetingEdges(self.decisions)

    async def batched_edges(
        self, frontier: Sequence[NodeKey], direction: str, kinds: frozenset[str], cap: int
    ) -> list[_RawEdge]:
        """The edges read in batches for a whole frontier: people, decisions and meetings."""
        edges = await frontier_people_edges(self.hubs, frontier, direction, kinds, cap)
        edges.extend(await frontier_decision_edges(self.decisions, frontier, direction, kinds, cap))
        edges.extend(await frontier_meeting_edges(self.meetings, frontier, direction, kinds, cap))
        return edges

    async def filter(self, edges: list[_RawEdge]) -> list[_RawEdge]:
        nodes: set[NodeKey] = set()
        journals: set[int] = set()
        for edge in edges:
            for endpoint in (edge.source, edge.target):
                if endpoint is not None:
                    nodes.add(endpoint)
            if edge.via_journal_id is not None:
                journals.add(edge.via_journal_id)
        await self._load_journals(journals)
        # Attachments, commits and pull requests make the visibility of their containers matter too.
        await self.load(nodes)
        await self.hubs.load(node for node in nodes if node[0] in HUB_TYPES)
        await self._load_broken_scopes(
            {e.broken_project_id for e in edges if e.broken_ref is not None}
            | {e.unless_wiki_of for e in edges if e.unless_wiki_of is not None}
        )
        # A hand-entered SHA never reveals a commit the reader could not see otherwise:
        # unless a visible issue links that commit, it stays a bare SHA.
        # Two typed prefixes of one visible commit name the same node: keep one edge.
        merged: set[tuple[NodeKey | None, NodeKey | None]] = set()
        kept: list[_RawEdge] = []
        for edge in edges:
            if edge.fallback is not None and edge.target is not None:
                if not self.visible(edge.target):
                    edge.target = edge.fallback
                elif (edge.source, edge.target) in merged:
                    continue
                merged.add((edge.source, edge.target))
            kept.append(edge)
        edges = kept
        return [e for e in edges if self._shows(e)]

    def _shows(self, e: _RawEdge) -> bool:
        """Whether the reader may see *e*, once ``filter`` has loaded what it needs."""
        if e.unless_wiki_of is not None and e.unless_wiki_of in self._wiki_projects:
            return False  # the own-wiki reading of [[KEY:Page]]: this reader sees the link into KEY's wiki
        return (
            (e.source is None or self.visible(e.source))
            and (e.target is not None and self.visible(e.target) or e.target is None and self._broken_visible(e))
            and (e.via_journal_id is None or self._journals.get(e.via_journal_id, False))
        )

    def _broken_visible(self, edge: _RawEdge) -> bool:
        """Whether a link to a missing target may be shown: only where the reader could see the target.

        A missing ``ACME-99`` is shown only to a reader who may view issues
        in ACME, and a missing wiki page only to one who may read ACME's wiki.
        Anyone else would otherwise learn that the project exists (a key of
        an unknown project is never stored) or, by comparing with the links
        to its existing issues, which are left out, which of them exist. So
        for them a missing target is left out exactly like a hidden one. An
        attachment named by id has no project to judge by and is left out.
        A missing wiki page of a project whose wiki module is off is left out
        for everyone, admins included.
        """
        if edge.broken_ref is None:
            return False
        project_id = edge.broken_project_id
        if edge.broken_target_type == TARGET_WIKI_PAGE:
            return project_id in self._wiki_projects
        if edge.broken_target_type == TARGET_ISSUE and project_id is not None:
            # The issue tracking module binds administrators too (``_load_broken_scopes``).
            return project_id in self._issue_projects
        if is_global_admin(self.user):
            return True
        if project_id is None:
            return False
        return project_id in self._issue_projects or project_id in self._wiki_projects

    async def _load_broken_scopes(self, project_ids: set[int | None]) -> None:
        """Record in which of *project_ids* the reader may view issues, and read the wiki (module on).

        The modules bind global admins too.
        """
        from specivo.services.permission_service import Permission, projects_granting

        wanted = {p for p in project_ids if p is not None} - self._scopes_loaded
        if not wanted:
            return
        projects = list((await self.session.execute(select(Project).where(Project.id.in_(wanted)))).scalars())
        self._issue_projects |= await projects_granting(
            self.session, self.user, projects, Permission.VIEW_ISSUES, module=True
        )
        self._wiki_projects |= await projects_granting(
            self.session, self.user, projects, Permission.VIEW_WIKI, module=True
        )
        self._scopes_loaded |= wanted

    async def load(self, nodes: Iterable[NodeKey]) -> None:
        """Decide, in one batch per item type, which of the item *nodes* the reader may see.

        Hub nodes are left to ``self.hubs``. The answers are cached: a node
        is checked once per reader, however many reads share it.
        """
        by_type: dict[str, set[Any]] = defaultdict(set)
        for node_type, node_id in nodes:
            by_type[node_type].add(node_id)
        for name, handler in ITEM_TYPES.items():
            known = self._visible[name]
            ids = {i for i in by_type.get(name, ()) if not handler.needs_no_check(i)} - known.keys()
            if not ids:
                continue
            visible = await handler.load_visible(self, ids)
            for item_id in ids:
                known[item_id] = item_id in visible

    def visible(self, node: NodeKey) -> bool:
        """Whether the reader may see *node*, as loaded; an unknown type is ``UnknownItemTypeError``."""
        node_type, node_id = node
        if node_type in HUB_TYPES:
            return self.hubs.visible(node)
        if item_type(node_type).needs_no_check(node_id):
            return True
        return self._visible[node_type].get(node_id, False)

    async def _load_journals(self, ids: set[int]) -> None:
        ids = ids - self._journals.keys()
        if not ids:
            return
        # Private notes are shown to admins only, as on the issue page and in
        # the API, and to an admin's project-limited key only in its projects.
        private: dict[int, int] = {
            journal_id: project_id
            for journal_id, project_id in await self.session.execute(
                select(Journal.id, Journal.project_id).where(Journal.id.in_(ids), Journal.is_private.is_(True))
            )
        }
        for journal_id in ids:
            self._journals[journal_id] = journal_id not in private or admin_reaches(self.user, private[journal_id])

    async def describe(
        self, graph: LinkGraph, root: NodeKey, nodes: list[NodeKey], *, count_attachments: bool = False
    ) -> None:
        """Fill in the nodes (in the order found) and edges of *graph* from its raw edges."""
        refs = await self._describe_nodes(set(nodes))
        await self.hubs.load([root])
        refs.update(await self.hubs.describe(nodes))
        for hub, degree in (await self.hubs.degrees(n for n in nodes if n[0] in HUB_TYPES)).items():
            if hub in refs:
                refs[hub].degree = degree
        if count_attachments:
            for item, count in (await attachment_counts(self.session, self.user, refs)).items():
                refs[item].attachments = count
        graph.root = refs.get(root)
        graph.nodes = [refs[n] for n in nodes if n != root and n in refs]
        graph.keys = {node.ref: key for key, node in refs.items()}
        if len(graph.raw_edges) > ENTITY_LINKS_MAX_EDGES:
            # The nearest edges come first (the walk's order): the cut drops the farthest.
            graph.raw_edges = graph.raw_edges[:ENTITY_LINKS_MAX_EDGES]
            graph.truncated = True
        journal_refs = await self._journal_refs({e.via_journal_id for e, _ in graph.raw_edges if e.via_journal_id})
        broken_projects = await self._project_keys({e.broken_project_id for e, _ in graph.raw_edges if e.broken_ref})
        root_ref = graph.root.ref if graph.root else None
        described: list[tuple[_RawEdge, LinkEdge]] = []
        for raw, adjacent in graph.raw_edges:
            source = refs[raw.source].ref if raw.source in refs else None
            if raw.target is not None:
                target = refs[raw.target].ref if raw.target in refs else None
            elif raw.broken_ref is not None:
                target = raw.broken_ref.replace("{project}", broken_projects.get(raw.broken_project_id or 0, "?"))
            else:
                target = None
            if source is None or target is None:
                continue
            direction = None
            if adjacent and root_ref is not None:
                direction = "out" if source == root_ref else "in"
            edge = LinkEdge(
                source=source,
                target=target,
                kind=raw.kind,
                direction=direction,
                label=raw.label,
                relation_type=raw.relation_type,
                via=journal_refs[raw.via_journal_id][0] if raw.via_journal_id in journal_refs else None,
                via_url=journal_refs[raw.via_journal_id][1] if raw.via_journal_id in journal_refs else None,
                broken=raw.target is None,
                suggested=raw.suggested or raw.kind == KIND_SIMILAR,
                passage=raw.passage,
                anchor=raw.anchor,
                excerpt=raw.excerpt,
                quote=raw.quote,
                at=raw.at,
            )
            graph.edges.append(edge)
            described.append((raw, edge))
        await fill_provenance(self.session, self.user, described)
        graph.raw_edges = []

    async def _describe_nodes(self, nodes: set[NodeKey]) -> dict[NodeKey, LinkNode]:
        """The display data of the item *nodes*, by type; hubs are described by ``self.hubs``.

        Cached like the visibility answers: reads sharing this reader describe
        their common nodes (the root above all) once. Each read gets its own
        copies, since a read fills in counts and statuses of its own.
        """
        by_type: dict[str, set[Any]] = defaultdict(set)
        for node_type, node_id in nodes:
            by_type[node_type].add(node_id)
        for name, handler in ITEM_TYPES.items():
            ids = {
                i for i in by_type.get(name, ()) if not handler.needs_no_check(i) and (name, i) not in self._described
            }
            if not ids:
                continue
            found = await handler.describe(self.session, ids)
            for item_id in ids:
                self._described[(name, item_id)] = found.get((name, item_id))
        return {key: replace(node) for key in nodes if (node := self._described.get(key)) is not None}

    async def _journal_refs(self, ids: set[int | None]) -> dict[int, tuple[str, str]]:
        """``journal id -> (ref, url)``: ``ACME-12#3`` and the comment's anchor on the issue page."""
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        out: dict[int, tuple[str, str]] = {}
        rows = await self.session.execute(
            select(
                Journal.id,
                Journal.sequence,
                Issue.project_key,
                Issue.sequence_number,
                Project.key,
                WikiPage.slug,
            )
            .outerjoin(Issue, Issue.id == Journal.issue_id)
            .outerjoin(WikiPage, WikiPage.id == Journal.wiki_page_id)
            .outerjoin(Wiki, Wiki.id == WikiPage.wiki_id)
            .outerjoin(Project, Project.id == Wiki.project_id)
            .where(Journal.id.in_(wanted))
        )
        for journal_id, sequence, issue_project_key, issue_number, project_key, slug in rows:
            if slug is not None:
                out[journal_id] = (wiki_ref(project_key, slug, sequence), wiki_url(project_key, slug))
            else:
                url = f"{issue_url(issue_ref(issue_project_key, issue_number))}#journal-{journal_id}"
                out[journal_id] = (issue_ref(issue_project_key, issue_number, sequence), url)
        return out

    async def _project_keys(self, ids: set[int | None]) -> dict[int, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        return {
            pid: key
            for pid, key in await self.session.execute(select(Project.id, Project.key).where(Project.id.in_(wanted)))
        }


async def resolve_root(session: AsyncSession, user: User, ref: str, *, hubs: bool = False) -> NodeKey:
    """Resolve an issue (``ACME-12``, ``issue:ACME-12``), wiki page (``wiki:ACME/slug``) or hub ref *user* may see.

    Hub refs (``tag:ACME/<name>``, ``component:ACME/<value>``,
    ``metadata:ACME/<key>/<value>``, ``version:ACME/<name>``,
    ``sprint:ACME/<name>``, ``user:<login>``) are resolved by
    ``entity_link_nodes.resolve_hub_root`` when *hubs* is true; otherwise
    they are not found, so an issue or page route never serves a hub.
    Item refs go to their type's handler (``entity_link_types``); a ref of a
    type that cannot be a root is not found.

    An issue the user may not see is not found (404), as everywhere else; a
    wiki the user may not read is refused like the wiki pages themselves.
    """
    from specivo.core.exceptions import NotFoundError

    ref = ref.strip()
    if is_hub_ref(ref):
        if not hubs:
            raise NotFoundError(f"Issue {ref!r} not found")
        return await resolve_hub_root(session, user, ref)
    return await resolve_item_ref(session, user, ref)
