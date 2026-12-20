"""Which link sources a full rebuild can skip: those whose text has not changed since their links were built.

``EntityLinkService.rebuild_source`` records, per source, a digest of what its
links were built from (``link_source_digests``): the text, the project, the
owner (a comment's issue or wiki page) and the version of the link extraction
(``LINK_EXTRACTION_VERSION``). A full rebuild computes the same digest for a
page of sources in a few queries (:func:`sources_to_rebuild`) and rebuilds only
those whose digest differs or is missing, plus those holding an unresolved
link: a target named in an unchanged text can exist by now (a project created
under the key, a page renamed to the slug), and only a rebuild resolves it.

The batched loader here and ``EntityLinkService._load_source`` read the same
text, project and owner; ``tests/integration/test_link_rebuild_resume.py``
fails when a rebuilt source is not then found unchanged.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.secret_box import derive_key
from specivo.models.attachment import Attachment
from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
    SOURCE_ISSUE,
    SOURCE_JOURNAL,
    SOURCE_WIKI_PAGE,
    EntityLink,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.link_source_digest import LinkSourceDigest
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.wiki import Wiki, WikiContent, WikiPage

#: Bump when the links a given text yields change (the parser, the resolution rules): every
#: stored digest then differs, and the next full rebuild rebuilds every source.
LINK_EXTRACTION_VERSION = 1

#: How long before a build a change to a target still makes the source stale. A change is
#: stamped with its transaction's start, which can precede a build that read the target
#: before the change committed; no write transaction is expected to run this long.
STALE_MARGIN = timedelta(minutes=10)

_UNRESOLVED = and_(
    EntityLink.target_issue_id.is_(None),
    EntityLink.target_wiki_page_id.is_(None),
    EntityLink.target_attachment_id.is_(None),
)
_SOURCE_COLUMNS = {
    SOURCE_ISSUE: EntityLink.source_issue_id,
    SOURCE_JOURNAL: EntityLink.source_journal_id,
    SOURCE_WIKI_PAGE: EntityLink.source_wiki_page_id,
}


def instance_origin() -> str | None:
    """This instance's URL: links to its own pages count as mentions."""
    try:
        return get_settings().app_url
    except ValueError:  # unconfigured (ValidationError, SettingsError): no URL is this instance's
        return None


@lru_cache(maxsize=1)
def _digest_key(secret_key: str) -> bytes:
    return base64.urlsafe_b64decode(derive_key(secret_key, "link-source-digest"))


def text_digest(project_id: int, owner: tuple[str, int | None], text: str) -> bytes:
    """A keyed digest of the source; old digests are replaced at the next full rebuild."""
    digest = hashlib.blake2b(digest_size=16, key=_digest_key(get_settings().secret_key))
    head = f"{LINK_EXTRACTION_VERSION}|{instance_origin() or ''}|{project_id}|{owner[0]}:{owner[1]}|"
    digest.update(head.encode())
    digest.update(text.encode("utf-8", "surrogatepass"))
    return digest.digest()


async def record(
    session: AsyncSession, source_type: str, source_id: int, digest: bytes, *, dropped: bool = False
) -> None:
    """Remember that the source's links were just built from *digest*; *dropped*: a candidate stored no row."""
    stmt = pg_insert(LinkSourceDigest).values(
        source_type=source_type, source_id=source_id, digest=digest, has_dropped_candidates=dropped
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["source_type", "source_id"],
        set_={
            "digest": stmt.excluded.digest,
            "has_dropped_candidates": stmt.excluded.has_dropped_candidates,
            "built_at": func.now(),
        },
    )
    await session.execute(stmt)


async def forget(session: AsyncSession, source_type: str, source_id: int) -> None:
    """Drop the digest of a source that is gone (or in the trash)."""
    await session.execute(
        delete(LinkSourceDigest).where(
            LinkSourceDigest.source_type == source_type, LinkSourceDigest.source_id == source_id
        )
    )


async def sources_to_rebuild(session: AsyncSession, source_type: str, ids: Sequence[int]) -> list[int]:
    """The ids among *ids* whose links may differ from what a rebuild would store now.

    A source is rebuilt when its text changed since its links were built (or
    they never were), when it holds an unresolved link or dropped a candidate
    (the target may exist by now), when it was built before the newest project
    or key change (a key may name another project now), or when a target it
    links to changed (``_stale_targets``).
    """
    if not ids:
        return []
    current = await current_digests(session, source_type, ids)
    stored = {
        source_id: (digest, dropped, built_at)
        for source_id, digest, dropped, built_at in await session.execute(
            select(
                LinkSourceDigest.source_id,
                LinkSourceDigest.digest,
                LinkSourceDigest.has_dropped_candidates,
                LinkSourceDigest.built_at,
            ).where(LinkSourceDigest.source_type == source_type, LinkSourceDigest.source_id.in_(ids))
        )
    }
    epoch = await _key_epoch(session)
    column = _SOURCE_COLUMNS[source_type]
    unresolved = set((await session.execute(select(column).where(column.in_(ids), _UNRESOLVED).distinct())).scalars())
    stale = await _stale_targets(session, source_type, ids)

    def changed(source_id: int) -> bool:
        row, now = stored.get(source_id), current.get(source_id)
        if row is None or now is None:
            return True
        digest, dropped, built_at = row
        return digest != now or dropped or (epoch is not None and built_at - STALE_MARGIN < epoch)

    return [source_id for source_id in ids if source_id in unresolved or source_id in stale or changed(source_id)]


async def _key_epoch(session: AsyncSession) -> datetime | None:
    """When a project key last came into use: the newest project, or the newest key change."""
    created = await session.scalar(select(func.max(Project.created_at)))
    renamed = await session.scalar(select(func.max(ProjectKeyAlias.renamed_at)))
    return max((t for t in (created, renamed) if t is not None), default=None)


async def _stale_targets(session: AsyncSession, source_type: str, ids: Sequence[int]) -> set[int]:
    """Sources with a link whose target changed, or may resolve elsewhere, since the links were built.

    The text alone does not fix a link. A target page moved to the trash,
    renamed or moved to another wiki, or an issue moved or renumbered changes
    what the same text resolves to; so does a page reached through a redirect
    (a new page may take the old slug) and a newer file of the same name (the
    newest wins). Projects are not compared here: their row changes for
    unrelated reasons, the end of every rebuild among them; a new project or
    key change is caught by the key epoch in ``sources_to_rebuild``.

    A change counts from ``STALE_MARGIN`` before the build: its timestamp is
    its transaction's start, which can be earlier than a build that read the
    target before the change committed.
    """
    column = _SOURCE_COLUMNS[source_type]
    since = LinkSourceDigest.built_at - STALE_MARGIN
    stmt = (
        select(column)
        .join(
            LinkSourceDigest,
            and_(LinkSourceDigest.source_type == source_type, LinkSourceDigest.source_id == column),
        )
        .outerjoin(WikiPage, WikiPage.id == EntityLink.target_wiki_page_id)
        .outerjoin(Issue, Issue.id == EntityLink.target_issue_id)
        .where(
            column.in_(ids),
            or_(
                WikiPage.deleted_at.is_not(None),
                WikiPage.updated_at > since,
                WikiPage.slug != EntityLink.target_ref,
                Issue.updated_at > since,
                and_(EntityLink.kind == KIND_ATTACHMENT_LINK, _newer_file(since)),
            ),
        )
        .distinct()
    )
    return {source_id for source_id in (await session.execute(stmt)).scalars() if source_id is not None}


def _newer_file(since: Any) -> Any:
    """A file named like the link's target, added to the source's project after *since*.

    The project's issue, comment and wiki-page files: every file the resolver
    may pick for the source (an issue's text looks only at its own issue's,
    a subset).
    """
    project = EntityLink.source_project_id
    return exists().where(
        Attachment.filename == EntityLink.target_ref,
        Attachment.created_at > since,
        or_(
            and_(
                Attachment.container_type == "Issue",
                Attachment.container_id.in_(select(Issue.id).where(Issue.project_id == project)),
            ),
            and_(
                Attachment.container_type == "Journal",
                Attachment.container_id.in_(select(Journal.id).where(Journal.project_id == project)),
            ),
            and_(
                Attachment.container_type == "WikiPage",
                Attachment.container_id.in_(
                    select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project)
                ),
            ),
        ),
    )


async def current_digests(session: AsyncSession, source_type: str, ids: Sequence[int]) -> dict[int, bytes]:
    """The digest of each source's text as it is now; a source that is gone has none."""
    if source_type == SOURCE_ISSUE:
        rows = await session.execute(select(Issue.id, Issue.project_id, Issue.description).where(Issue.id.in_(ids)))
        return {i: text_digest(p, ("issue", i), text or "") for i, p, text in rows}
    if source_type == SOURCE_JOURNAL:
        return await _journal_digests(session, ids)
    if source_type == SOURCE_WIKI_PAGE:
        return await _page_digests(session, ids)
    raise ValueError(f"Unknown link source type: {source_type!r}")


async def _journal_digests(session: AsyncSession, ids: Sequence[int]) -> dict[int, bytes]:
    issue_project = select(Issue.project_id).where(Issue.id == Journal.issue_id).scalar_subquery()
    page_project = (
        select(Wiki.project_id)
        .join(WikiPage, WikiPage.wiki_id == Wiki.id)
        .where(WikiPage.id == Journal.wiki_page_id)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(
            Journal.id,
            Journal.notes,
            Journal.issue_id,
            Journal.wiki_page_id,
            func.coalesce(issue_project, page_project),
        ).where(Journal.id.in_(ids))
    )
    found: dict[int, bytes] = {}
    for journal_id, notes, issue_id, page_id, project_id in rows:
        if project_id is None:
            continue
        owner = ("issue", issue_id) if issue_id is not None else ("wiki_page", page_id)
        found[journal_id] = text_digest(project_id, owner, notes or "")
    return found


async def _page_digests(session: AsyncSession, ids: Sequence[int]) -> dict[int, bytes]:
    pages = _pairs(
        await session.execute(
            select(WikiPage.id, Wiki.project_id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(WikiPage.id.in_(ids), WikiPage.deleted_at.is_(None))
        )
    )
    if not pages:
        return {}
    latest = (
        select(WikiContent.page_id, WikiContent.text)
        .where(WikiContent.page_id.in_(list(pages)))
        .order_by(WikiContent.page_id, WikiContent.version.desc())
        .ext(distinct_on(WikiContent.page_id))
    )
    texts = _pairs(await session.execute(latest))
    return {i: text_digest(p, ("wiki_page", i), texts.get(i) or "") for i, p in pages.items()}


def _pairs(rows: Iterable[Sequence[Any]]) -> dict[Any, Any]:
    """Two-column rows as a dict (``dict(result)`` would treat the result as a mapping)."""
    return {row[0]: row[1] for row in rows}
