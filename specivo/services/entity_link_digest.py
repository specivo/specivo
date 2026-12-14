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

import hashlib
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.models.entity_link import SOURCE_ISSUE, SOURCE_JOURNAL, SOURCE_WIKI_PAGE, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.link_source_digest import LinkSourceDigest
from specivo.models.project import Project
from specivo.models.wiki import Wiki, WikiContent, WikiPage

#: Bump when the links a given text yields change (the parser, the resolution rules): every
#: stored digest then differs, and the next full rebuild rebuilds every source.
LINK_EXTRACTION_VERSION = 1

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
    from specivo.core.config import get_settings

    try:
        return get_settings().app_url
    except Exception:  # outside a configured environment no URL is this instance's  # noqa: BLE001
        return None


def text_digest(project_id: int, owner: tuple[str, int | None], text: str) -> bytes:
    """The digest of what a source's links are built from (16 bytes)."""
    digest = hashlib.blake2b(digest_size=16)
    head = f"{LINK_EXTRACTION_VERSION}|{instance_origin() or ''}|{project_id}|{owner[0]}:{owner[1]}|"
    digest.update(head.encode())
    digest.update(text.encode("utf-8", "surrogatepass"))
    return digest.digest()


async def record(session: AsyncSession, source_type: str, source_id: int, digest: bytes) -> None:
    """Remember that the source's links were just built from *digest*."""
    stmt = pg_insert(LinkSourceDigest).values(source_type=source_type, source_id=source_id, digest=digest)
    stmt = stmt.on_conflict_do_update(
        index_elements=["source_type", "source_id"], set_={"digest": stmt.excluded.digest, "built_at": func.now()}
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
    """The ids among *ids* to rebuild: text changed since the links were built, never built, or a link unresolved."""
    if not ids:
        return []
    current = await current_digests(session, source_type, ids)
    stored_rows = await session.execute(
        select(LinkSourceDigest.source_id, LinkSourceDigest.digest).where(
            LinkSourceDigest.source_type == source_type, LinkSourceDigest.source_id.in_(ids)
        )
    )
    stored = _pairs(stored_rows)
    column = _SOURCE_COLUMNS[source_type]
    unresolved = set((await session.execute(select(column).where(column.in_(ids), _UNRESOLVED).distinct())).scalars())
    stale = await _stale_targets(session, source_type, ids)
    return [
        source_id
        for source_id in ids
        if source_id in unresolved
        or source_id in stale
        or current.get(source_id) is None
        or stored.get(source_id) != current[source_id]
    ]


async def _stale_targets(session: AsyncSession, source_type: str, ids: Sequence[int]) -> set[int]:
    """Sources with a link whose target changed after the links were built.

    The text alone does not fix a link: a target page moved to the trash,
    renamed or moved to another wiki, an issue moved, or a project whose key
    changed all change what the same text resolves to.
    """
    column = _SOURCE_COLUMNS[source_type]
    target_project = aliased(Project)
    prefix_project = aliased(Project)
    built = LinkSourceDigest.built_at
    stmt = (
        select(column)
        .join(
            LinkSourceDigest,
            and_(LinkSourceDigest.source_type == source_type, LinkSourceDigest.source_id == column),
        )
        .outerjoin(WikiPage, WikiPage.id == EntityLink.target_wiki_page_id)
        .outerjoin(Issue, Issue.id == EntityLink.target_issue_id)
        .outerjoin(target_project, target_project.id == EntityLink.target_project_id)
        .outerjoin(prefix_project, prefix_project.id == EntityLink.prefix_project_id)
        .where(
            column.in_(ids),
            or_(
                WikiPage.deleted_at.is_not(None),
                WikiPage.updated_at > built,
                Issue.updated_at > built,
                target_project.updated_at > built,
                prefix_project.updated_at > built,
            ),
        )
        .distinct()
    )
    return {source_id for source_id in (await session.execute(stmt)).scalars() if source_id is not None}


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
