"""Stored glossary mentions: matching issues and wiki pages against a project's curated terms.

The rule is ``glossary_matcher``; this module reads the sources and keeps
``concept_mentions`` in step with it (transcript passages are matched by
``glossary_passages`` with the same reconciliation, :func:`reconcile`). A rule mention has origin ``rule``,
detail ``glossary``, confidence 1.0, ``match_count`` (how often the concept's
terms occur in the source) and the first match as passage and span.

Precedence, one row per concept and source:

- a rule's match replaces a model's (``llm``) row for the same concept and
  source, keeping its id and any confirmation;
- a rejected mention is never brought back nor changed;
- a rule row whose terms no longer occur (a removed alias, a changed text)
  is deleted, unless it was rejected;
- the concept's terms are only those of curated, not archived concepts: an
  archived concept's rule mentions go (:func:`purge_inactive`);
- a source that left the project (moved, deleted, in the trash) loses the
  project's rule mentions.

Running it twice changes nothing: rows are updated only when a value
changed, and keep their ids.

Rows are written by id with Core statements that skip a row rejected since
it was read, so a rejection made meanwhile is never undone.

Matching holds the project's glossary lock (``concept_store.lock_project``)
from before it reads the terms until its transaction ends, taken before any
mention is written (only the ids of the projects to lock are read first), as
extraction and the glossary writes (merge included) take it: a merge cannot delete a concept between the read of the
terms and the insert of its mention. Several projects are locked lowest id
first.

The compiled term set is cached per project in each process, keyed by a
digest of the project's active terms (:func:`terms_fingerprint`), so a
glossary change made in another process is seen at the next read.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, delete, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert

from specivo.core.sql_ids import id_in
from specivo.models.concept import SOURCE_PASSAGE, ConceptMention, ConceptTerm, EntityConcept
from specivo.models.issue import Issue
from specivo.models.provenance import ORIGIN_RULE
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.services.concept_store import lock_project
from specivo.services.glossary_matcher import (
    MATCHER_VERSION,
    CompiledTerms,
    ConceptHit,
    TermSpec,
    compile_terms,
    hits_by_concept,
)
from specivo.services.glossary_text import issue_text, page_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

Item = tuple[str, int]
#: A source of a mention: an issue or page by id, or a transcript passage (``("passage", uuid)``).
SourceKey = tuple[str, Any]

#: ``origin_detail`` of a glossary rule's mention.
RULE_GLOSSARY = "glossary"
#: Sources read and written per batch.
BATCH_SIZE = 200
#: Projects whose compiled terms one process keeps.
_CACHE_SIZE = 32

_cache: OrderedDict[int, tuple[str, CompiledTerms]] = OrderedDict()


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


def _active() -> Any:
    return and_(EntityConcept.curated_at.is_not(None), EntityConcept.archived_at.is_(None))


async def terms_fingerprint(session: AsyncSession, project_id: int) -> str:
    """A digest of the project's active terms (concept, text, case) and the matcher version.

    It changes exactly when what the matcher reads changes, so a description
    edit neither recompiles the terms nor counts as a glossary change.
    """
    entry = func.concat(ConceptTerm.concept_id, ":", ConceptTerm.match_case, ":", ConceptTerm.term)
    digest = await session.scalar(
        select(func.md5(func.coalesce(func.string_agg(entry, aggregate_order_by(literal("|"), ConceptTerm.id)), "")))
        .join(EntityConcept, EntityConcept.id == ConceptTerm.concept_id)
        .where(ConceptTerm.project_id == project_id, _active())
    )
    return f"v{MATCHER_VERSION}:{digest}"


async def compiled_terms(session: AsyncSession, project_id: int) -> CompiledTerms:
    """The project's active terms compiled, from this process's cache while the fingerprint holds."""
    fingerprint = await terms_fingerprint(session, project_id)
    cached = _cache.get(project_id)
    if cached is not None and cached[0] == fingerprint:
        _cache.move_to_end(project_id)
        return cached[1]
    rows = await session.execute(
        select(ConceptTerm.concept_id, ConceptTerm.term, ConceptTerm.match_case)
        .join(EntityConcept, EntityConcept.id == ConceptTerm.concept_id)
        .where(ConceptTerm.project_id == project_id, _active())
    )
    compiled = compile_terms(TermSpec(concept_id, term, match_case) for concept_id, term, match_case in rows)
    _cache[project_id] = (fingerprint, compiled)
    _cache.move_to_end(project_id)
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return compiled


async def lock_projects(session: AsyncSession, project_ids: Iterable[int]) -> None:
    """Take the glossary lock of each of *project_ids*, lowest id first, until the transaction ends."""
    for project_id in sorted(set(project_ids)):
        await lock_project(session, project_id)


def invalidate(project_id: int) -> None:
    """Forget this process's compiled terms of *project_id* (a glossary change)."""
    _cache.pop(project_id, None)


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def _source_column(source_type: str) -> Any:
    return ConceptMention.source_issue_id if source_type == "issue" else ConceptMention.source_wiki_page_id


def _item_of(mention: ConceptMention) -> SourceKey:
    return mention.source_key


async def source_texts(session: AsyncSession, project_id: int, items: Iterable[Item]) -> dict[Item, str]:
    """The text of each of *items* that is a live issue or wiki page of *project_id* (see ``glossary_text``).

    In id order, issues first (and ``hits_by_concept`` gives each source's concepts in the order of
    their first match): the order new rule mentions are inserted in, so their ids (which break the
    ties between equal confidences in every concept read) never depend on the query plan.
    """
    issue_ids = sorted({i for t, i in items if t == "issue"})
    page_ids = sorted({i for t, i in items if t == "wiki_page"})
    out: dict[Item, str] = {}
    if issue_ids:
        rows = await session.execute(
            select(Issue.id, Issue.subject, Issue.description)
            .where(id_in(Issue.id, issue_ids), Issue.project_id == project_id)
            .order_by(Issue.id)
        )
        for issue_id, subject, description in rows:
            out[("issue", issue_id)] = issue_text(subject, description)
    if page_ids:
        latest = (
            select(WikiContent.page_id, func.max(WikiContent.version).label("version"))
            .where(id_in(WikiContent.page_id, page_ids))
            .group_by(WikiContent.page_id)
            .subquery()
        )
        rows = await session.execute(
            select(WikiPage.id, WikiPage.title, WikiContent.text)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .outerjoin(latest, latest.c.page_id == WikiPage.id)
            .outerjoin(WikiContent, and_(WikiContent.page_id == WikiPage.id, WikiContent.version == latest.c.version))
            .where(id_in(WikiPage.id, page_ids), Wiki.project_id == project_id, WikiPage.deleted_at.is_(None))
            .order_by(WikiPage.id)
        )
        for page_id, title, text in rows:
            out[("wiki_page", page_id)] = page_text(title, text)
    return out


async def _project_mentions(session: AsyncSession, project_id: int, items: Sequence[Item]) -> list[ConceptMention]:
    """The mentions of *items* by concepts of *project_id* (any origin), to be reconciled."""
    parts = []
    for source_type in ("issue", "wiki_page"):
        ids = [i for t, i in items if t == source_type]
        if ids:
            parts.append(_source_column(source_type).in_(ids))
    if not parts:
        return []
    rows = await session.execute(
        select(ConceptMention)
        .join(EntityConcept, EntityConcept.id == ConceptMention.concept_id)
        .where(EntityConcept.project_id == project_id, or_(*parts))
        .order_by(ConceptMention.id)
    )
    return list(rows.scalars())


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class MatchSummary:
    """What one call wrote: rows inserted, changed (a model's taken over included) and deleted."""

    sources: int = 0
    inserted: int = 0
    updated: int = 0
    deleted: int = 0

    def add(self, other: MatchSummary) -> None:
        self.sources += other.sources
        self.inserted += other.inserted
        self.updated += other.updated
        self.deleted += other.deleted


def _rule_columns() -> dict[str, Any]:
    from specivo.services.provenance import stamp

    return stamp(None, ORIGIN_RULE, RULE_GLOSSARY).columns()


def _hit_values(row: ConceptMention, hit: ConceptHit, rule: dict[str, Any]) -> dict[str, Any]:
    """The columns of *row* that differ from the rule's mention of *hit* (a model's row takes the rule's provenance)."""
    values: dict[str, Any] = {
        "passage": hit.passage,
        "span_start": hit.span_start,
        "span_end": hit.span_end,
        "confidence": 1.0,
        "match_count": hit.match_count,
    }
    if row.origin != ORIGIN_RULE:
        values.update(rule)
    return {column: value for column, value in values.items() if getattr(row, column) != value}


def _source_columns(item: SourceKey) -> dict[str, Any]:
    return {
        "source_issue_id": item[1] if item[0] == "issue" else None,
        "source_wiki_page_id": item[1] if item[0] == "wiki_page" else None,
        "source_passage_id": item[1] if item[0] == SOURCE_PASSAGE else None,
    }


Hits = dict[SourceKey, dict[int, ConceptHit]]


def _reconcile(
    existing: list[ConceptMention], hits: Hits, rule: dict[str, Any]
) -> tuple[list[tuple[int, dict[str, Any]]], list[int]]:
    """The changes of the stored rows that still match (a model's taken over), and the stale rule rows' ids."""
    changes: list[tuple[int, dict[str, Any]]] = []
    stale: list[int] = []
    for row in existing:
        if row.rejected_at is not None:
            continue
        hit = hits.get(_item_of(row), {}).get(row.concept_id)
        if hit is not None:
            values = _hit_values(row, hit, rule)
            if values:
                changes.append((row.id, values))
        elif row.origin == ORIGIN_RULE:
            stale.append(row.id)
    return changes, stale


def _new_rows(
    existing: list[ConceptMention], hits: Hits, rule: dict[str, Any], extra: dict[str, Any]
) -> list[dict[str, Any]]:
    """Insert values of the hits no stored row holds yet (*extra*: columns every new row gets)."""
    held = {(_item_of(row), row.concept_id) for row in existing}
    return [
        {
            "concept_id": concept_id,
            **_source_columns(item),
            **extra,
            "passage": hit.passage,
            "span_start": hit.span_start,
            "span_end": hit.span_end,
            "confidence": 1.0,
            "match_count": hit.match_count,
            **rule,
        }
        for item, found in hits.items()
        for concept_id, hit in found.items()
        if (item, concept_id) not in held
    ]


async def _update_rows(session: AsyncSession, changes: list[tuple[int, dict[str, Any]]]) -> int:
    """Apply *changes* by id, never to a row rejected since it was read; how many rows changed."""
    updated = 0
    for row_id, values in changes:
        result = await session.execute(
            update(ConceptMention)
            .where(ConceptMention.id == row_id, ConceptMention.rejected_at.is_(None))
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        updated += int(getattr(result, "rowcount", 0) or 0)
    return updated


async def _delete_rows(session: AsyncSession, ids: list[int]) -> int:
    """Delete the stale rule rows *ids*, unless one was rejected since it was read."""
    if not ids:
        return 0
    result = await session.execute(
        delete(ConceptMention)
        .where(
            id_in(ConceptMention.id, ids), ConceptMention.origin == ORIGIN_RULE, ConceptMention.rejected_at.is_(None)
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def _insert_rows(session: AsyncSession, rows: list[dict[str, Any]]) -> int:
    # Stay below asyncpg's 32767 bind limit, even with passage fields and provenance.
    # A model's row written since the read wins the insert; the next run takes it over.
    inserted = 0
    for part in batched(rows, 1000, strict=False):
        result = await session.execute(
            pg_insert(ConceptMention).values(list(part)).on_conflict_do_nothing().returning(ConceptMention.id)
        )
        inserted += len(result.all())
    return inserted


async def match_sources(session: AsyncSession, project_id: int, sources: Sequence[Item]) -> MatchSummary:
    """Match *sources* against the curated terms of *project_id* and store the rule mentions.

    A source that is not a live issue or page of the project now loses the
    project's rule mentions. Takes the project's glossary lock first. Flushes; the caller commits.
    """
    items = list(dict.fromkeys((str(t), int(i)) for t, i in sources if t in ("issue", "wiki_page")))
    if not items:
        return MatchSummary()
    await lock_project(session, project_id)
    compiled = await compiled_terms(session, project_id)
    existing = await _project_mentions(session, project_id, items)
    if compiled.empty and not any(row.origin == ORIGIN_RULE for row in existing):
        return MatchSummary()
    texts = await source_texts(session, project_id, items) if not compiled.empty else {}
    hits: Hits = {item: hits_by_concept(text, compiled) for item, text in texts.items()}
    summary = await reconcile(session, existing, hits)
    summary.sources = len(items)
    return summary


async def reconcile(
    session: AsyncSession, existing: list[ConceptMention], hits: Hits, extra: dict[str, Any] | None = None
) -> MatchSummary:
    """Make the stored mentions *existing* of some sources equal the rule's *hits* in them (see the module docstring).

    A source with no entry in *hits* (gone, or matched against no terms) keeps
    only its rejected and its model's rows. *extra*: columns every new row
    gets (a passage's meeting).
    """
    rule = _rule_columns()
    changes, stale = _reconcile(existing, hits, rule)
    new = _new_rows(existing, hits, rule, extra or {})
    for row in existing:
        session.expunge(row)  # the statements below write by id; the loaded copies would go stale
    updated = await _update_rows(session, changes)
    deleted = await _delete_rows(session, stale)
    inserted = await _insert_rows(session, new)
    return MatchSummary(inserted=inserted, updated=updated, deleted=deleted)


async def forget_departed(session: AsyncSession, items: Sequence[Item]) -> int:
    """Delete the rule mentions of *items* by concepts of a project the item is no longer a live part of.

    The caller holds the glossary lock of those projects (:func:`mentioning_projects`).
    """
    deleted = 0
    for source_type in ("issue", "wiki_page"):
        ids = [i for t, i in items if t == source_type]
        if not ids:
            continue
        column = _source_column(source_type)
        if source_type == "issue":
            here = select(Issue.id).where(Issue.id == column, Issue.project_id == EntityConcept.project_id)
        else:
            here = (
                select(WikiPage.id)
                .join(Wiki, Wiki.id == WikiPage.wiki_id)
                .where(
                    WikiPage.id == column, Wiki.project_id == EntityConcept.project_id, WikiPage.deleted_at.is_(None)
                )
            )
        concepts = select(EntityConcept.id).where(
            EntityConcept.id == ConceptMention.concept_id, ~here.exists().correlate(EntityConcept, ConceptMention)
        )
        result = await session.execute(
            delete(ConceptMention)
            .where(column.in_(ids), ConceptMention.origin == ORIGIN_RULE, concepts.exists())
            .execution_options(synchronize_session=False)
        )
        deleted += int(getattr(result, "rowcount", 0) or 0)
    return deleted


async def mentioning_projects(session: AsyncSession, items: Sequence[Item]) -> set[int]:
    """The projects whose concepts have a rule mention in one of *items* (whose lock :func:`forget_departed` needs)."""
    out: set[int] = set()
    for source_type in ("issue", "wiki_page"):
        ids = [i for t, i in items if t == source_type]
        if ids:
            out.update(
                await session.scalars(
                    select(EntityConcept.project_id)
                    .join(ConceptMention, ConceptMention.concept_id == EntityConcept.id)
                    .where(_source_column(source_type).in_(ids), ConceptMention.origin == ORIGIN_RULE)
                    .distinct()
                )
            )
    return out


async def _projects_of(session: AsyncSession, items: Sequence[Item]) -> dict[int, list[Item]]:
    """The live items among *items*, by the project they are in now."""
    out: dict[int, list[Item]] = {}
    issue_ids = [i for t, i in items if t == "issue"]
    page_ids = [i for t, i in items if t == "wiki_page"]
    if issue_ids:
        for issue_id, project_id in await session.execute(
            select(Issue.id, Issue.project_id).where(id_in(Issue.id, issue_ids))
        ):
            out.setdefault(project_id, []).append(("issue", issue_id))
    if page_ids:
        for page_id, project_id in await session.execute(
            select(WikiPage.id, Wiki.project_id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(id_in(WikiPage.id, page_ids), WikiPage.deleted_at.is_(None))
        ):
            out.setdefault(project_id, []).append(("wiki_page", page_id))
    return out


async def match_items(session: AsyncSession, items: Iterable[Item]) -> MatchSummary:
    """Match issues and wiki pages of any projects (the link rebuild's sources), each against its project's terms.

    Other kinds of items are ignored. Takes the glossary lock of every project concerned first (where the items
    are, and whose concepts they are mentioned by), lowest id first. Flushes; the caller commits.
    """
    wanted = list(dict.fromkeys((str(t), int(i)) for t, i in items if t in ("issue", "wiki_page")))
    summary = MatchSummary()
    if not wanted:
        return summary
    by_project = await _projects_of(session, wanted)
    await lock_projects(session, {*by_project, *(await mentioning_projects(session, wanted))})
    summary.deleted += await forget_departed(session, wanted)
    for project_id, project_items in sorted(by_project.items()):
        summary.add(await match_sources(session, project_id, project_items))
    return summary


async def purge_inactive(session: AsyncSession, project_id: int) -> int:
    """Delete the rule mentions (not rejected) of the project's archived or extracted concepts.

    Takes the project's glossary lock first.
    """
    await lock_project(session, project_id)
    inactive = select(EntityConcept.id).where(EntityConcept.project_id == project_id, ~_active())
    result = await session.execute(
        delete(ConceptMention)
        .where(
            ConceptMention.concept_id.in_(inactive),
            ConceptMention.origin == ORIGIN_RULE,
            ConceptMention.rejected_at.is_(None),
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def project_items(session: AsyncSession, project_id: int, after: Item | None, limit: int) -> list[Item]:
    """The next *limit* issues, then live wiki pages, of *project_id* after *after* (keyset order)."""
    out: list[Item] = []
    if after is None or after[0] == "issue":
        last = after[1] if after is not None else 0
        ids = await session.scalars(
            select(Issue.id).where(Issue.project_id == project_id, Issue.id > last).order_by(Issue.id).limit(limit)
        )
        out = [("issue", i) for i in ids]
        if len(out) == limit:
            return out
        after = ("wiki_page", 0)
    ids = await session.scalars(
        select(WikiPage.id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(Wiki.project_id == project_id, WikiPage.deleted_at.is_(None), WikiPage.id > after[1])
        .order_by(WikiPage.id)
        .limit(limit - len(out))
    )
    return out + [("wiki_page", i) for i in ids]
