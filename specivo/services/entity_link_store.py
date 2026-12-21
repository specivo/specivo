"""Writing the text links of one source: a diff against what is stored, so kept links keep their row.

:func:`store_text_links` makes the text-link rows of one source (an issue
description, a comment, a wiki page) equal the rows parsed from its text now.
A link still in the text keeps its row: its id and ``created_at`` stay, and only a target that was resolved or
moved, a changed label or the source's project after a move, is updated. Links gone from the text are deleted,
new ones inserted with origin ``text``. Typed links of the source are never
touched. The caller (``EntityLinkService.rebuild_source``) holds the source's
and the projects' advisory locks.

:func:`wiki_link_rows` turns a wiki link the parse found into its rows: which
wiki ``[[Page]]``, ``[[KEY:Page]]`` (both its readings) and a
``wiki:KEY/slug`` mention point at.

:func:`resolve_issue_keys` is the one resolution of ``KEY-123`` refs to
issue ids for stored links (text links, the issue-key rule of passage
links): a current key, a ref the issue had before a move, or a number under
a project's old key. It does not look at who reads: stored links are
filtered when they are read.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlalchemy import Select, delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
    KIND_MENTION,
    KIND_WIKI_LINK,
    SOURCE_ISSUE,
    SOURCE_JOURNAL,
    SOURCE_WIKI_PAGE,
    TARGET_ATTACHMENT,
    TARGET_ISSUE,
    TARGET_WIKI_PAGE,
    TEXT_KINDS,
    EntityLink,
)
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import ProjectKeyAlias
from specivo.models.provenance import ORIGIN_TEXT
from specivo.services.entity_link_source import TextLinkSource
from specivo.services.markdown_service import FoundLink

# The column of ``entity_links`` holding each source type's id.
SOURCE_COLUMNS = {
    SOURCE_ISSUE: "source_issue_id",
    SOURCE_JOURNAL: "source_journal_id",
    SOURCE_WIKI_PAGE: "source_wiki_page_id",
}
# What a rebuild may change on a kept text link: its resolved target and its label.
_MUTABLE_FIELDS = (
    "target_issue_id",
    "target_wiki_page_id",
    "target_attachment_id",
    "display_text",
    "prefix_project_id",
)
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
    # The own-wiki reading of ``[[KEY:rest]]``: the project ``KEY`` names (see ``wiki_link_rows``).
    prefix_project_id: int | None = None
    # Kept only when its target exists (see ``wiki_link_rows``); never stored itself.
    only_if_resolved: bool = False

    @property
    def key(self) -> tuple[str, str, int | None, str]:
        return (self.kind, self.target_type, self.target_project_id, self.target_ref)


def wiki_link_rows(link: FoundLink, own_project_id: int, project_ids: dict[str, int]) -> list[TextLinkRow]:
    """The rows of a wiki link the parse found; none when it names no page.

    ``[[Page]]`` is a ``wiki_link`` into the text's own wiki. A link to a page
    URL or a ``wiki:KEY/slug`` mention is a ``mention`` of that page.

    ``[[KEY:Page]]`` reads two ways, and the page shows each reader one of
    them: a link into ``KEY``'s wiki to a reader who may read it, else the
    title ``KEY:Page`` of the own wiki (``wiki_link_keys``), exactly as when no
    project has the key. So when a project has the key, both rows are stored:
    the cross-project one, and the own-wiki one carrying that project
    (``prefix_project_id``), which the reads show only to readers who may not
    read its wiki. A reader then gets the same graph for a hidden project and
    for a key no project has.

    The own-wiki reading is kept only when that page exists
    (``only_if_resolved``): a broken ``[[Word:rest]]`` is not stored, whether
    ``Word`` names a project or not, since its broken row would otherwise tell
    the two apart. A plain ``[[Word Rest]]`` to the same slug is stored broken
    as usual. The own key (``[[ACME:Page]]`` in ACME) has a single reading.
    """
    label = link.label[:255] if link.label else None
    if link.project_key is not None:
        project_id = project_ids.get(link.project_key)
        if project_id is None or not link.target:
            return []
        return [TextLinkRow(KIND_MENTION, TARGET_WIKI_PAGE, project_id, link.target[:255], label)]
    rows: list[TextLinkRow] = []
    prefix_id = project_ids.get(link.prefixed[0]) if link.prefixed is not None else None
    if prefix_id is not None and link.prefixed is not None:
        rows.append(TextLinkRow(KIND_WIKI_LINK, TARGET_WIKI_PAGE, prefix_id, link.prefixed[1][:255], label))
        if prefix_id == own_project_id:
            return rows
    if link.target:
        own = TextLinkRow(KIND_WIKI_LINK, TARGET_WIKI_PAGE, own_project_id, link.target[:255], label)
        own.only_if_resolved = link.prefixed is not None
        own.prefix_project_id = prefix_id
        rows.append(own)
    return rows


def link_rows(link: FoundLink, own_project_id: int, project_ids: dict[str, int]) -> list[TextLinkRow]:
    """The rows one link the parse found makes; none when it names nothing stored (see ``wiki_link_rows``).

    An issue reference whose key no project has (``UTF-8``, ``SHA-256``, or a
    project not created yet) makes none.
    """
    label = link.label[:255] if link.label else None
    if link.kind == "wiki":
        return wiki_link_rows(link, own_project_id, project_ids)
    if link.kind == "issue":
        project_id = project_ids.get(link.target.rpartition("-")[0])
        return [] if project_id is None else [TextLinkRow(KIND_MENTION, TARGET_ISSUE, project_id, link.target, label)]
    if link.kind == "file":
        return [TextLinkRow(KIND_ATTACHMENT_LINK, TARGET_ATTACHMENT, own_project_id, link.target[:255], label)]
    if link.kind == "attachment":
        return [TextLinkRow(KIND_MENTION, TARGET_ATTACHMENT, None, link.target, label)]
    return []


def _source_column(source_type: str) -> str:
    name = SOURCE_COLUMNS.get(source_type)
    if name is None:
        raise ValueError(f"Unknown link source type: {source_type!r}")
    return name


async def store_text_links(
    session: AsyncSession, source: TextLinkSource, rows: Iterable[TextLinkRow], *, source_dated: bool = False
) -> None:
    """Make the stored text links of *source* equal *rows*; new rows dated now, or by the source if *source_dated*.

    Only a full rebuild, an import or a restore passes *source_dated*: their
    rows stand for links that may have been in the text for years. A live
    edit adds the link now, so its row is dated now.
    """
    """Make the text links of one source equal *rows*, keeping the row of each link still there."""
    column = _source_column(source.source_type)
    existing = (
        await session.scalars(
            select(EntityLink)
            .where(getattr(EntityLink, column) == source.source_id, EntityLink.kind.in_(TEXT_KINDS))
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
        if link.source_project_id != source.project_id:  # the source moved to another project
            link.source_project_id = source.project_id
    if gone:
        await session.execute(
            delete(EntityLink).where(EntityLink.id.in_(gone)).execution_options(synchronize_session=False)
        )
    session.add_all(
        EntityLink(
            source_type=source.source_type,
            source_project_id=source.project_id,
            created_at=source.created_at if source_dated else func.now(),
            indexed_at=func.now(),
            kind=r.kind,
            target_type=r.target_type,
            target_issue_id=r.target_issue_id,
            target_wiki_page_id=r.target_wiki_page_id,
            target_attachment_id=r.target_attachment_id,
            target_project_id=r.target_project_id,
            target_ref=r.target_ref,
            display_text=r.display_text,
            prefix_project_id=r.prefix_project_id,
            origin=ORIGIN_TEXT,
            **{column: source.source_id},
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
