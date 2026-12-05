"""Writing the text links of one source: a diff against what is stored, so kept links keep their row.

:func:`store_text_links` makes the text-link rows of one source (an issue
description, a comment, a wiki page) equal the rows parsed from its text now.
A link still in the text keeps its row: its id and ``created_at`` (when it
first appeared in the source) stay, and only a target that was resolved or
moved, a changed label or the source's project after a move, is updated. Links gone from the text are deleted,
new ones inserted with origin ``text``. Typed links of the source are never
touched. The caller (``EntityLinkService.rebuild_source``) holds the source's
and the projects' advisory locks.

:func:`wiki_link_row` turns a wiki link the parse found into its row: which
wiki ``[[Page]]``, ``[[KEY:Page]]`` and a ``wiki:KEY/slug`` mention point at.

:func:`resolve_issue_keys` is the one resolution of ``KEY-123`` refs to
issue ids for stored links (text links, the issue-key rule of passage
links): a current key, a ref the issue had before a move, or a number under
a project's old key. It does not look at who reads: stored links are
filtered when they are read.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlalchemy import Select, delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import (
    KIND_MENTION,
    KIND_WIKI_LINK,
    SOURCE_ISSUE,
    SOURCE_JOURNAL,
    SOURCE_WIKI_PAGE,
    TARGET_WIKI_PAGE,
    TEXT_KINDS,
    EntityLink,
)
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import ProjectKeyAlias
from specivo.models.provenance import ORIGIN_TEXT
from specivo.services.markdown_service import FoundLink

# The column of ``entity_links`` holding each source type's id.
SOURCE_COLUMNS = {
    SOURCE_ISSUE: "source_issue_id",
    SOURCE_JOURNAL: "source_journal_id",
    SOURCE_WIKI_PAGE: "source_wiki_page_id",
}
# What a rebuild may change on a kept text link: its resolved target and its label.
_MUTABLE_FIELDS = ("target_issue_id", "target_wiki_page_id", "target_attachment_id", "display_text")
# Refs resolved per query.
_RESOLVE_BATCH = 100


@dataclass(slots=True)
class TextLinkRow:
    """One text link parsed from a source, with its target resolved when it exists."""

    kind: str
    target_type: str
    target_project_id: int | None
    target_ref: str
    display_text: str | None
    target_issue_id: int | None = None
    target_wiki_page_id: int | None = None
    target_attachment_id: int | None = None
    # Kept only when its target exists (see ``wiki_link_row``); never stored itself.
    only_if_resolved: bool = False

    @property
    def key(self) -> tuple[str, str, int | None, str]:
        return (self.kind, self.target_type, self.target_project_id, self.target_ref)


def wiki_link_row(link: FoundLink, own_project_id: int, project_ids: dict[str, int]) -> TextLinkRow | None:
    """The row of a wiki link the parse found, or None when it names no page.

    ``[[Page]]`` is a ``wiki_link`` into the text's own wiki; ``[[KEY:Page]]``
    one into ``KEY``'s wiki when a project has that key, else into the own
    wiki under the whole text's slug (a title with a colon). A link to a
    page URL or a ``wiki:KEY/slug`` mention is a ``mention`` of that page.

    That last reading is kept only when the page exists (``only_if_resolved``):
    a broken ``[[Word:rest]]`` is not stored, as a key of an unknown project
    never is. Otherwise a reader could write ``[[GUESS:x]]`` and tell from the
    graph whether ``GUESS`` is a project they may not see: an unknown key
    would come back as a broken link of their own wiki, a hidden project's as
    nothing (left out for them).
    """
    if link.project_key is not None:
        kind, project_id, slug = KIND_MENTION, project_ids.get(link.project_key), link.target
    elif link.prefixed is not None and link.prefixed[0] in project_ids:
        kind, project_id, slug = KIND_WIKI_LINK, project_ids[link.prefixed[0]], link.prefixed[1]
    else:
        kind, project_id, slug = KIND_WIKI_LINK, own_project_id, link.target
    if project_id is None or not slug:
        return None
    label = link.label[:255] if link.label else None
    row = TextLinkRow(kind, TARGET_WIKI_PAGE, project_id, slug[:255], label)
    unknown_key = link.prefixed is not None and link.prefixed[0] not in project_ids
    row.only_if_resolved = link.project_key is None and unknown_key
    return row


def _source_column(source_type: str) -> str:
    name = SOURCE_COLUMNS.get(source_type)
    if name is None:
        raise ValueError(f"Unknown link source type: {source_type!r}")
    return name


async def store_text_links(
    session: AsyncSession, source_type: str, source_id: int, project_id: int, rows: Iterable[TextLinkRow]
) -> None:
    """Make the text links of one source equal *rows*, keeping the row of each link still there."""
    column = _source_column(source_type)
    existing = (
        await session.scalars(
            select(EntityLink)
            .where(getattr(EntityLink, column) == source_id, EntityLink.kind.in_(TEXT_KINDS))
            .execution_options(populate_existing=True)
        )
    ).all()
    wanted = {row.key: row for row in rows}
    gone: list[int] = []
    for link in existing:
        row = wanted.pop((link.kind, link.target_type, link.target_project_id, link.target_ref), None)
        if row is None:
            gone.append(link.id)
            continue
        for name in _MUTABLE_FIELDS:
            if getattr(link, name) != getattr(row, name):
                setattr(link, name, getattr(row, name))
        if link.source_project_id != project_id:  # the source moved to another project
            link.source_project_id = project_id
    if gone:
        await session.execute(
            delete(EntityLink).where(EntityLink.id.in_(gone)).execution_options(synchronize_session=False)
        )
    session.add_all(
        EntityLink(
            source_type=source_type,
            source_project_id=project_id,
            kind=r.kind,
            target_type=r.target_type,
            target_issue_id=r.target_issue_id,
            target_wiki_page_id=r.target_wiki_page_id,
            target_attachment_id=r.target_attachment_id,
            target_project_id=r.target_project_id,
            target_ref=r.target_ref,
            display_text=r.display_text,
            origin=ORIGIN_TEXT,
            **{column: source_id},
        )
        for r in wanted.values()
    )


async def delete_text_links(session: AsyncSession, source_type: str, source_id: int) -> None:
    """Delete the text links of one source (it is gone, or in the trash); typed links stay."""
    column = _source_column(source_type)
    await session.execute(
        delete(EntityLink)
        .where(getattr(EntityLink, column) == source_id, EntityLink.kind.in_(TEXT_KINDS))
        .execution_options(synchronize_session=False)
    )


def _pairs(refs: Iterable[str]) -> list[tuple[str, int]]:
    pairs: list[tuple[str, int]] = []
    for ref in sorted(set(refs)):
        key, _, number = ref.rpartition("-")
        if key and number.isdigit():
            pairs.append((key, int(number)))
    return pairs


#: The lookups, in order: a current key, a ref from before a move, a number under an old project key.
_RESOLVERS: list[Callable[[list[tuple[str, int]]], Select[str, int, int]]] = [
    lambda pairs: select(Issue.project_key, Issue.sequence_number, Issue.id).where(
        tuple_(Issue.project_key, Issue.sequence_number).in_(pairs)
    ),
    lambda pairs: select(
        IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number, IssueRefAlias.issue_id
    ).where(tuple_(IssueRefAlias.old_project_key, IssueRefAlias.old_sequence_number).in_(pairs)),
    lambda pairs: (
        select(ProjectKeyAlias.old_key, Issue.sequence_number, Issue.id)
        .join(Issue, Issue.project_id == ProjectKeyAlias.project_id)
        .where(tuple_(ProjectKeyAlias.old_key, Issue.sequence_number).in_(pairs))
    ),
]


async def resolve_issue_keys(session: AsyncSession, refs: Iterable[str]) -> dict[str, int]:
    """The issue id of each ``KEY-123`` in *refs* that names an issue, by any reader; see the module docstring."""
    pairs = _pairs(refs)
    ids: dict[str, int] = {}
    for i in range(0, len(pairs), _RESOLVE_BATCH):
        rest = pairs[i : i + _RESOLVE_BATCH]
        for lookup in _RESOLVERS:
            if not rest:
                break
            for key, number, issue_id in await session.execute(lookup(rest)):
                ids.setdefault(f"{key}-{number}", issue_id)
            rest = [p for p in rest if f"{p[0]}-{p[1]}" not in ids]
    return ids
