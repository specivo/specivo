"""Suggested links: document vectors, the nearest neighbours they suggest, and accepting or dismissing them.

Vectors
-------
:func:`refresh_vectors` gives every issue and wiki page whose chunks carry
embeddings of a model one document vector: the mean of those chunk
embeddings, L2-normalised (``l2_normalize(avg(embedding))``, one statement).
The embedding task calls it for the sources it has just embedded, and the
nightly sweep for a whole project, so vectors follow the chunks they come from.

Suggestions
-----------
:func:`compute_for_project` (the sweep) and :func:`compute_for_items` (after a
source was embedded again) store, per item, its ``SIMILAR_LINKS_TOP_K``
nearest issues and as many nearest pages in the same project with the same
model, ranked by cosine similarity, that pass the project's threshold. The
threshold is checked on the *centred* cosine: both vectors minus the mean
vector of the project. Every document vector shares a large common direction,
so two unrelated items of one project already score close to 0.9 raw, while
centred they score about 0 and pairs people link about 0.3. The stored score
stays the raw cosine. A project with fewer than ``SIMILAR_LINKS_MIN_ITEMS``
vectors gets none: its mean is mostly its own items. Pairs already linked by any stored
or structured edge (a text link, a typed link, a relation, parent and child)
and pairs someone accepted or dismissed are skipped, so a dismissed pair never
comes back for that model. The neighbour search is exact (every vector of
the project and kind, for every item) while a project holds at most
``SIMILAR_LINKS_INDEX_ABOVE`` (20,000) vectors of a kind; above that, the
neighbours of that kind come from the model's HNSW index, one approximate
search per item filtered to the project and kind, so a sweep of a large
project grows with n log n instead of n squared. The suggestions are computed
for no reader either way: who sees one is decided when it is read (below).
All SQL on the vectors is in :mod:`specivo.search.vectors`.

Reading
-------
:func:`pending_suggestions` lists the open suggestions of one item for the
link graph (edge kind ``similar``); pairs linked since the last computation
are left out there too. Visibility is the link graph reader's: a suggestion is
shown only when the reader may see both items.

Deciding
--------
Accepting and dismissing are in :mod:`specivo.services.link_suggestion_decisions`.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, false, func, or_, select, text, true, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    SIMILAR_LINKS_CANDIDATE_MARGIN,
    SIMILAR_LINKS_DEFAULT_THRESHOLD,
    SIMILAR_LINKS_INDEX_ABOVE,
    SIMILAR_LINKS_INDEX_CHUNK,
    SIMILAR_LINKS_INDEX_EF_SEARCH,
    SIMILAR_LINKS_INDEX_STATEMENT_SECONDS,
    SIMILAR_LINKS_MAX_THRESHOLD,
    SIMILAR_LINKS_MIN_ITEMS,
    SIMILAR_LINKS_MIN_THRESHOLD,
    SIMILAR_LINKS_TOP_K,
)
from specivo.core.error_text import describe_error
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.sql_ids import id_in
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.link_suggestion import (
    ITEM_ISSUE,
    ITEM_TYPES,
    ITEM_WIKI_PAGE,
    METHOD_EMBEDDING,
    METHOD_KEYWORD,
    STATUS_SUGGESTED,
    EntitySuggestion,
    pair_key,
)
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.search import SearchSource
from specivo.models.wiki import Wiki, WikiPage
from specivo.search import vectors
from specivo.services import cross_project_suggestions as cross
from specivo.services import keyword_similarity
from specivo.services import link_suggestion_policy as policy
from specivo.services.entity_link_neighbours import links_touching

logger = logging.getLogger(__name__)

Item = tuple[str, int]
Pair = tuple[Item, Item]

#: Project settings key: the centred cosine similarity a suggestion needs in this project.
THRESHOLD_SETTING = "similar_links_threshold"

#: First key of the two-key advisory lock taken per project while its suggestions are computed.
_COMPUTE_LOCK_NAMESPACE = int(LockNamespace.LINK_SUGGESTIONS)

#: Values per ``IN (...)``.
_BATCH = 500

OP_ACCEPT = "accept"
OP_DISMISS = "dismiss"
OPS = (OP_ACCEPT, OP_DISMISS)


def similarity_threshold(settings: dict[str, Any] | None) -> float:
    """The centred cosine similarity a suggestion needs in a project with these *settings*."""
    raw = (settings or {}).get(THRESHOLD_SETTING)
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return SIMILAR_LINKS_DEFAULT_THRESHOLD
    return min(max(float(raw), SIMILAR_LINKS_MIN_THRESHOLD), SIMILAR_LINKS_MAX_THRESHOLD)


async def default_model_id(session: AsyncSession) -> int | None:
    """The id of the default embedding model, whose vectors suggestions are made from."""
    return await policy.active_model_id(session)


# ---------------------------------------------------------------------------
# Document vectors
# ---------------------------------------------------------------------------


def _source_scope(project_id: int | None, items: Iterable[Item] | None) -> Any:
    clauses: list[Any] = [policy.enabled_source()]
    if project_id is not None:
        clauses.append(SearchSource.project_id == project_id)
    if items is not None:
        wanted = sorted(set(items))
        clauses.append(tuple_(SearchSource.source_type, SearchSource.entity_id).in_(wanted) if wanted else false())
    return and_(*clauses)


async def refresh_vectors(
    session: AsyncSession, model_id: int, *, project_id: int | None = None, items: Iterable[Item] | None = None
) -> set[Item]:
    """Bring the document vectors of a project's (or of *items*') issues and pages in line with their chunks.

    An item with at least one chunk embedded by *model_id* gets the mean of
    those embeddings, L2-normalised; one without loses its vector. Returns the
    items whose vector was written, changed or removed.
    """
    item_list = None if items is None else list(items)
    scope = _source_scope(project_id, item_list)
    changed_ids = await vectors.refresh_entity_vectors(session, model_id, scope)
    if not changed_ids:
        return set()
    rows = await session.execute(
        select(SearchSource.source_type, SearchSource.entity_id).where(id_in(SearchSource.id, changed_ids))
    )
    changed = {(t, i) for t, i in rows}
    # A removed vector's source may be gone (a deleted issue): report the items asked about too.
    if item_list is not None and len(changed) < len(changed_ids):
        changed |= set(item_list)
    return changed


# ---------------------------------------------------------------------------
# Pairs already linked, or already decided
# ---------------------------------------------------------------------------


def _ids(items: Iterable[Item], item_type: str) -> list[int]:
    return sorted({i for t, i in items if t == item_type})


async def linked_pairs(
    session: AsyncSession,
    *,
    note_ok: ColumnElement[bool] | None,
    project_id: int | None = None,
    items: Iterable[Item] | None = None,
) -> set[Pair]:
    """Pairs of issues and pages joined by a stored link or a structured edge, touching the project or *items*.

    Stored: text links (in descriptions, comments and pages) and typed links
    between two items. Structured: relations, and parent and child (issues and
    pages). Shared tags, versions and other hubs do not count: they are not a
    link between the two. *note_ok* filters the notes whose links count.
    """
    item_list = [] if items is None else list(items)
    issue_ids, page_ids = _ids(item_list, ITEM_ISSUE), _ids(item_list, ITEM_WIKI_PAGE)
    if project_id is None and not issue_ids and not page_ids:
        return set()
    pairs = await _stored_link_pairs(session, project_id, issue_ids, page_ids, note_ok)
    pairs |= await _structured_pairs(session, project_id, issue_ids, page_ids)
    return pairs


def _link_source_item(
    src_issue: int | None, src_page: int | None, j_issue: int | None, j_page: int | None
) -> Item | None:
    """The item whose text holds a link: its issue or page, or the issue or page of its comment."""
    if src_issue is not None:
        return (ITEM_ISSUE, src_issue)
    if src_page is not None:
        return (ITEM_WIKI_PAGE, src_page)
    if j_issue is not None:
        return (ITEM_ISSUE, j_issue)
    if j_page is not None:
        return (ITEM_WIKI_PAGE, j_page)
    return None


async def _stored_link_pairs(
    session: AsyncSession,
    project_id: int | None,
    issue_ids: list[int],
    page_ids: list[int],
    note_ok: ColumnElement[bool] | None,
) -> set[Pair]:
    stmt = (
        select(
            EntityLink.source_issue_id,
            EntityLink.source_wiki_page_id,
            Journal.issue_id,
            Journal.wiki_page_id,
            EntityLink.target_issue_id,
            EntityLink.target_wiki_page_id,
        )
        .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
        .where(or_(EntityLink.target_issue_id.is_not(None), EntityLink.target_wiki_page_id.is_not(None)))
    )
    if note_ok is not None:
        stmt = stmt.where(note_ok)
    if project_id is not None:
        stmt = stmt.where(or_(EntityLink.source_project_id == project_id, EntityLink.target_project_id == project_id))
    else:
        stmt = stmt.where(EntityLink.id.in_(links_touching(issue_ids, page_ids)))
    pairs: set[Pair] = set()
    for src_issue, src_page, j_issue, j_page, dst_issue, dst_page in await session.execute(stmt):
        source = _link_source_item(src_issue, src_page, j_issue, j_page)
        target: Item = (ITEM_ISSUE, int(dst_issue)) if dst_issue is not None else (ITEM_WIKI_PAGE, int(dst_page or 0))
        if source is not None and source != target:
            pairs.add(pair_key(source, target))
    return pairs


async def _structured_pairs(
    session: AsyncSession, project_id: int | None, issue_ids: list[int], page_ids: list[int]
) -> set[Pair]:
    """Relations and parent/child between issues, and parent/child between wiki pages."""
    pairs: set[Pair] = set()
    issue_scope: Any = select(Issue.id).where(Issue.project_id == project_id) if project_id is not None else issue_ids
    if project_id is not None or issue_ids:
        relations = select(IssueRelation.issue_from_id, IssueRelation.issue_to_id).where(
            or_(id_in(IssueRelation.issue_from_id, issue_scope), id_in(IssueRelation.issue_to_id, issue_scope))
        )
        for a, b in await session.execute(relations):
            pairs.add(pair_key((ITEM_ISSUE, a), (ITEM_ISSUE, b)))
        hierarchy = select(Issue.id, Issue.parent_id).where(
            Issue.parent_id.is_not(None), or_(id_in(Issue.id, issue_scope), id_in(Issue.parent_id, issue_scope))
        )
        for child, parent in await session.execute(hierarchy):
            pairs.add(pair_key((ITEM_ISSUE, child), (ITEM_ISSUE, int(parent or 0))))
    page_scope: Any = (
        select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project_id)
        if project_id is not None
        else page_ids
    )
    if project_id is not None or page_ids:
        hierarchy = select(WikiPage.id, WikiPage.parent_id).where(
            WikiPage.parent_id.is_not(None), or_(id_in(WikiPage.id, page_scope), id_in(WikiPage.parent_id, page_scope))
        )
        for child, parent in await session.execute(hierarchy):
            pairs.add(pair_key((ITEM_WIKI_PAGE, child), (ITEM_WIKI_PAGE, int(parent or 0))))
    return pairs


def _row_pair(row: EntitySuggestion) -> Pair:
    return (row.source, row.target)


def _involving(items: Iterable[Item]) -> Any:
    item_list = list(items)
    return or_(_end_in(item_list, "source"), _end_in(item_list, "target"))


def _end_in(items: list[Item], end: str) -> Any:
    """The suggestion's *end* (``source`` or ``target``) is one of *items*."""
    issue_ids, page_ids = _ids(items, ITEM_ISSUE), _ids(items, ITEM_WIKI_PAGE)
    conditions = []
    if issue_ids:
        conditions.append(id_in(getattr(EntitySuggestion, f"{end}_issue_id"), issue_ids))
    if page_ids:
        conditions.append(id_in(getattr(EntitySuggestion, f"{end}_wiki_page_id"), page_ids))
    return or_(*conditions) if conditions else false()


async def _decided_pairs(
    session: AsyncSession, model_id: int | None, *, project_id: int | None = None, items: Iterable[Item] | None = None
) -> set[Pair]:
    """Pairs accepted or dismissed for *model_id* that touch the project's items or *items*."""
    stmt = select(EntitySuggestion).where(
        EntitySuggestion.model_id == model_id, EntitySuggestion.status != STATUS_SUGGESTED
    )
    if project_id is not None:
        issues = select(Issue.id).where(Issue.project_id == project_id)
        pages = select(WikiPage.id).join(Wiki, Wiki.id == WikiPage.wiki_id).where(Wiki.project_id == project_id)
        stmt = stmt.where(
            or_(
                EntitySuggestion.project_id == project_id,
                EntitySuggestion.source_issue_id.in_(issues),
                EntitySuggestion.target_issue_id.in_(issues),
                EntitySuggestion.source_wiki_page_id.in_(pages),
                EntitySuggestion.target_wiki_page_id.in_(pages),
            )
        )
    else:
        stmt = stmt.where(_involving(items or []))
    return {_row_pair(row) for row in (await session.execute(stmt)).scalars()}


# ---------------------------------------------------------------------------
# Computing suggestions
# ---------------------------------------------------------------------------


def passes_threshold(centred: float, threshold: float) -> bool:
    """Whether a pair with this centred cosine may be suggested (``NaN``, from a vector equal to the mean, may not)."""
    return centred >= threshold


@dataclass(slots=True)
class _Neighbour:
    item: Item
    project_id: int
    other: Item
    score: float  # raw cosine: the order, and the stored score
    centred: float  # similarity used for the threshold; centred for vectors
    other_project_id: int | None = None

    @property
    def target_project(self) -> int:
        return self.other_project_id if self.other_project_id is not None else self.project_id


async def _neighbours(
    session: AsyncSession, model_id: int, project_id: int, *, items: Iterable[Item] | None = None
) -> list[_Neighbour]:
    issue_ids: list[int] = []
    page_ids: list[int] = []
    if items is not None:
        item_list = sorted(set(items))
        issue_ids, page_ids = _ids(item_list, ITEM_ISSUE), _ids(item_list, ITEM_WIKI_PAGE)
        if not issue_ids and not page_ids:
            return []
    peers = await cross.peer_projects(session, project_id, policy.SuggestionMethod(METHOD_EMBEDDING, model_id))
    rows = await vectors.entity_neighbours(
        session,
        model_id,
        candidates=SIMILAR_LINKS_TOP_K + SIMILAR_LINKS_CANDIDATE_MARGIN,
        min_items=SIMILAR_LINKS_MIN_ITEMS,
        project_id=project_id if items is None else None,
        issue_ids=issue_ids,
        page_ids=page_ids,
        index_above=SIMILAR_LINKS_INDEX_ABOVE,
        ef_search=SIMILAR_LINKS_INDEX_EF_SEARCH,
        peer_ids=peers,
    )
    return [
        _Neighbour(
            (r.item_type, r.item_id),
            r.project_id,
            (r.other_type, r.other_id),
            float(r.score),
            float(r.centred),
            r.other_project_id,
        )
        for r in rows
    ]


async def _thresholds(
    session: AsyncSession, neighbours: list[_Neighbour], threshold: Callable[[dict[str, Any] | None], float]
) -> dict[int, float]:
    project_ids = sorted({nb.project_id for nb in neighbours} | {nb.target_project for nb in neighbours})
    rows = await session.execute(select(Project.id, Project.settings).where(Project.id.in_(project_ids)))
    return {pid: threshold(settings) for pid, settings in rows}


async def _lock_compute(session: AsyncSession, project_id: int) -> None:
    if await session.scalar(select(cross.instance_enabled())):
        # Cross-project computations may replace the same pending pairs from either end.
        await _lock_project(session, 0)
    await _lock_project(session, project_id)


async def _lock_project(session: AsyncSession, project_id: int) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(_COMPUTE_LOCK_NAMESPACE, project_id)))


def _pick(
    neighbours: list[_Neighbour], thresholds: dict[int, float], skip: set[Pair]
) -> dict[Pair, tuple[float, int, int]]:
    """The top-k admissible issues and top-k pages of each item, as ``pair -> (score, source project, target project)``.

    *neighbours* come best raw score first; a neighbour is admissible when its
    centred score passes the project's threshold and the pair is not in *skip*.
    """
    chosen: dict[Pair, tuple[float, int, int]] = {}
    taken: dict[tuple[Item, str], int] = defaultdict(int)
    for nb in neighbours:
        if taken[(nb.item, nb.other[0])] >= SIMILAR_LINKS_TOP_K:
            continue
        threshold = max(
            thresholds.get(nb.project_id, SIMILAR_LINKS_DEFAULT_THRESHOLD),
            thresholds.get(nb.target_project, SIMILAR_LINKS_DEFAULT_THRESHOLD),
        )
        if not passes_threshold(nb.centred, threshold):
            continue
        pair = pair_key(nb.item, nb.other)
        if pair in skip:
            continue
        taken[(nb.item, nb.other[0])] += 1
        if pair not in chosen or chosen[pair][0] < nb.score:
            projects = (nb.project_id, nb.target_project)
            if pair[0] != nb.item:
                projects = projects[::-1]
            chosen[pair] = (nb.score, *projects)
    return chosen


async def _store(session: AsyncSession, model_id: int | None, chosen: dict[Pair, tuple[float, int, int]]) -> int:
    rows = []
    for (source, target), (score, project_id, target_project_id) in sorted(chosen.items()):
        rows.append(
            {
                "project_id": project_id,
                "target_project_id": target_project_id,
                "model_id": model_id,
                "method": METHOD_EMBEDDING if model_id is not None else METHOD_KEYWORD,
                "source_issue_id": source[1] if source[0] == ITEM_ISSUE else None,
                "source_wiki_page_id": source[1] if source[0] == ITEM_WIKI_PAGE else None,
                "target_issue_id": target[1] if target[0] == ITEM_ISSUE else None,
                "target_wiki_page_id": target[1] if target[0] == ITEM_WIKI_PAGE else None,
                # Rounding keeps a score of 1.0000001 (float error on identical vectors) inside the CHECK.
                "score": max(-1.0, min(1.0, round(score, 6))),
                "status": STATUS_SUGGESTED,
            }
        )
    stored = 0
    for i in range(0, len(rows), _BATCH):
        result = await session.execute(
            pg_insert(EntitySuggestion).values(rows[i : i + _BATCH]).on_conflict_do_nothing()
        )
        stored += int(getattr(result, "rowcount", 0) or 0)
    return stored


async def compute_for_project(session: AsyncSession, project_id: int, model_id: int | None = None) -> int:
    """Recompute every open suggestion of a project from fresh vectors; return how many are stored.

    Open suggestions of the project (of any model) are replaced; accepted and
    dismissed pairs stay as they are. A project ranked exactly is done in the
    caller's transaction, holding the project's compute lock until it ends; a
    project ranked through the index is done in committed chunks
    (:func:`compute_project_chunks`), all of them.
    """
    stored, _resume = await compute_project_chunks(session, project_id, model_id)
    return stored


async def compute_project_chunks(
    session: AsyncSession,
    project_id: int,
    model_id: int | None = None,
    *,
    after: Item | None = None,
    should_stop: Callable[[], bool] = lambda: False,
) -> tuple[int, Item | None]:
    """Recompute a project's open suggestions; ``(stored, where to resume or None when done)``.

    A project with at most ``SIMILAR_LINKS_INDEX_ABOVE`` vectors of each kind
    is ranked exactly, in one pass in the caller's transaction. A larger one
    is ranked through the index: its open suggestions are deleted and that is
    committed, then its items are ranked ``SIMILAR_LINKS_INDEX_CHUNK`` at a
    time, in (type, id) order, each chunk in a transaction of its own under
    ``SIMILAR_LINKS_INDEX_STATEMENT_SECONDS`` of statement timeout, committed.
    When *should_stop* says so between chunks (the task's soft time limit),
    the last item done comes back: a call with it as *after* goes on from
    there without deleting anything. Every pair is stored once whichever of
    its items' chunks finds it (the score is symmetric), so the chunks store
    what one pass would.
    """
    model_id = await policy.active_model_id(session, model_id)
    if after is None:
        await _lock_compute(session, project_id)
    settings = await session.scalar(select(Project.settings).where(Project.id == project_id))
    method = await policy.method_for(session, settings, project_id, model_id)
    if after is None:
        await cross.prune_disabled(session, project_id)
        await _delete_pending(session, EntitySuggestion.project_id == project_id)
    if method.name == METHOD_KEYWORD:
        if after is None:
            await keyword_similarity.refresh_profiles(session, project_id)
            await session.commit()
        return await _compute_keyword_chunks(session, project_id, after, should_stop)
    if after is None:
        if method.model_id is None:
            return 0, None
        await refresh_vectors(session, method.model_id, project_id=project_id)
        if not await _ranked_by_index(session, method.model_id, project_id):
            stored = await _compute_embedding(session, method.model_id, project_id)
            logger.info("Stored %d suggested link(s) in project %d", stored, project_id)
            return stored, None
        await session.commit()
    if method.model_id is None:
        return 0, None
    return await _compute_chunks(session, method.model_id, project_id, after, should_stop)


async def _compute_chunks(
    session: AsyncSession, model_id: int, project_id: int, after: Item | None, should_stop: Callable[[], bool]
) -> tuple[int, Item | None]:
    stored = 0
    while True:
        chunk = await _next_items(session, model_id, project_id, after)
        if not chunk:
            break
        await _lock_compute(session, project_id)
        await session.execute(
            text("SELECT set_config('statement_timeout', :limit, true)"),
            {"limit": f"{SIMILAR_LINKS_INDEX_STATEMENT_SECONDS}s"},
        )
        stored += await _compute_embedding(session, model_id, project_id, items=chunk)
        await session.commit()
        after = chunk[-1]
        if len(chunk) < SIMILAR_LINKS_INDEX_CHUNK:
            break
        if should_stop():
            logger.info("Project %d: %d suggested link(s) so far, resuming after %s", project_id, stored, after)
            return stored, after
    logger.info("Stored %d suggested link(s) in project %d, in chunks", stored, project_id)
    return stored, None


async def _compute_keyword_chunks(
    session: AsyncSession, project_id: int, after: Item | None, should_stop: Callable[[], bool]
) -> tuple[int, Item | None]:
    stored = 0
    while chunk := await keyword_similarity.profile_chunk(session, project_id, after, SIMILAR_LINKS_INDEX_CHUNK):
        await _lock_compute(session, project_id)
        items = [(kind, entity_id) for kind, entity_id, _ in chunk]
        stored += await _compute_keyword(session, project_id, sources=[r[2] for r in chunk], items=items)
        await session.commit()
        after = items[-1]
        if len(chunk) < SIMILAR_LINKS_INDEX_CHUNK:
            break
        if should_stop():
            return stored, after
    return stored, None


async def _ranked_by_index(session: AsyncSession, model_id: int, project_id: int) -> bool:
    """Whether the project holds more than ``SIMILAR_LINKS_INDEX_ABOVE`` vectors of a kind."""
    return await vectors.largest_entity_kind(session, model_id, project_id) > SIMILAR_LINKS_INDEX_ABOVE


async def _next_items(session: AsyncSession, model_id: int, project_id: int, after: Item | None) -> list[Item]:
    """The next ``SIMILAR_LINKS_INDEX_CHUNK`` items of the project with a vector, in (type, id) order."""
    return await vectors.entity_items_after(session, model_id, project_id, after, SIMILAR_LINKS_INDEX_CHUNK)


async def _rank_and_store(
    session: AsyncSession,
    method: policy.SuggestionMethod,
    project_id: int,
    neighbours: list[_Neighbour],
    items: list[Item] | None,
) -> int:
    if not neighbours:
        return 0
    scope = {"project_id": project_id} if items is None else {"items": items}
    skip = await linked_pairs(session, note_ok=Journal.is_private.is_not(True), **scope)
    skip |= await _decided_pairs(session, method.model_id, **scope)
    threshold = policy.keyword_threshold if method.name == METHOD_KEYWORD else similarity_threshold
    chosen = _pick(neighbours, await _thresholds(session, neighbours, threshold), skip)
    return await _store(session, method.model_id, chosen)


async def _compute_embedding(
    session: AsyncSession, model_id: int, project_id: int, *, items: list[Item] | None = None
) -> int:
    neighbours = await _neighbours(session, model_id, project_id, items=items)
    return await _rank_and_store(
        session, policy.SuggestionMethod(METHOD_EMBEDDING, model_id), project_id, neighbours, items
    )


async def _delete_pending(session: AsyncSession, scope: ColumnElement[bool]) -> None:
    await session.execute(
        delete(EntitySuggestion)
        .where(scope, EntitySuggestion.status == STATUS_SUGGESTED)
        .execution_options(synchronize_session=False)
    )


async def _compute_keyword(
    session: AsyncSession, project_id: int, *, sources: list[int] | None = None, items: list[Item] | None = None
) -> int:
    method = policy.SuggestionMethod(METHOD_KEYWORD)
    peers = await cross.peer_projects(session, project_id, method)
    rows = await keyword_similarity.neighbours(session, project_id, sources, peers)
    neighbours = [
        _Neighbour(
            (r.item_type, r.item_id), project_id, (r.other_type, r.other_id), r.score, r.score, r.other_project_id
        )
        for r in rows
    ]
    return await _rank_and_store(session, method, project_id, neighbours, items)


async def compute_for_items(
    session: AsyncSession, items: Iterable[Item], model_id: int | None = None, *, keyword_only: bool = False
) -> int:
    """Replace open suggestions of changed issues and pages using each project's method."""
    item_list = sorted({(t, int(i)) for t, i in items if t in ITEM_TYPES})
    if not item_list:
        return 0
    model_id = await policy.active_model_id(session, model_id)
    rows = await session.execute(
        select(SearchSource, Project.settings)
        .join(Project, Project.id == SearchSource.project_id)
        .where(_source_scope(None, item_list))
        .order_by(SearchSource.project_id)
    )
    by_project: dict[int, list[SearchSource]] = defaultdict(list)
    settings_by_project = {}
    for source, settings in rows:
        by_project[source.project_id].append(source)
        settings_by_project[source.project_id] = settings
    stored = 0
    if await session.scalar(select(cross.instance_enabled())):
        await _lock_project(session, 0)
    for project_id, sources in by_project.items():
        await _lock_project(session, project_id)
        settings = settings_by_project[project_id]
        method = await policy.method_for(session, settings, project_id, model_id)
        changed = [(s.source_type, s.entity_id) for s in sources]
        stored += await _replace_item_suggestions(
            session, project_id, method, changed, [s.id for s in sources], keyword_only
        )
    found = {(s.source_type, s.entity_id) for sources in by_project.values() for s in sources}
    missing = _involving(set(item_list) - found)
    await _delete_pending(session, missing & (EntitySuggestion.method == METHOD_KEYWORD if keyword_only else true()))
    return stored


async def _replace_item_suggestions(
    session: AsyncSession,
    project_id: int,
    method: policy.SuggestionMethod,
    items: list[Item],
    sources: list[int],
    keyword_only: bool,
) -> int:
    if keyword_only and method.name != METHOD_KEYWORD:
        return 0
    await _delete_pending(session, _involving(items))
    if method.name == METHOD_KEYWORD:
        await keyword_similarity.refresh_profiles(session, project_id, sources)
        return await _compute_keyword(session, project_id, sources=sources, items=items)
    if method.model_id is not None:
        return await _compute_embedding(session, method.model_id, project_id, items=items)
    return 0


async def projects_with_vectors_or_embeddings(session: AsyncSession, model_id: int) -> list[int]:
    """Projects with chunks of this model, for the model lifecycle's refresh."""
    stmt = (
        select(SearchSource.project_id)
        .where(policy.enabled_source(), vectors.source_has_embedding(model_id))
        .distinct()
        .order_by(SearchSource.project_id)
    )
    return list(await session.scalars(stmt))


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class PendingSuggestion:
    id: int
    other: Item
    score: float
    method: str


async def pending_suggestions(session: AsyncSession, item: Item, model_id: int | None) -> list[PendingSuggestion]:
    """Open suggestions of *item* for *model_id*, best first, without pairs that were linked since.

    Not filtered for any reader: the link graph reader drops the pairs whose
    other end the reader may not see.
    """
    return (await pending_suggestions_of(session, [item], model_id)).get(item, [])


async def pending_suggestions_of(
    session: AsyncSession,
    items: Iterable[Item],
    model_id: int | None,
    ends_ok: tuple[Any, Any] | None = None,
    *,
    note_ok: ColumnElement[bool] | None = None,
) -> dict[Item, list[PendingSuggestion]]:
    """:func:`pending_suggestions` of many items in a batch: each item's list as it would be alone.

    A suggestion between two of *items* is listed for both (a suggestion of an
    item to itself, once). The pairs linked since are read once for all the
    items: a pair that touches an item is in that set exactly when it is
    linked. *ends_ok*, the SQL conditions that the source and the target are
    items a reader may see, keeps only the suggestions whose other end is one
    (a graph read: its reader drops the others anyway). *note_ok* limits
    suppression to links in notes that reader may see.
    """
    wanted = list(dict.fromkeys(items))
    source_ok, target_ok = ends_ok if ends_ok is not None else (true(), true())
    involving = or_(_end_in(wanted, "source") & target_ok, _end_in(wanted, "target") & source_ok)
    result = await session.execute(
        select(EntitySuggestion, source_ok.label("source_ok"), target_ok.label("target_ok"))
        .where(cross.visible_scope(), EntitySuggestion.status == STATUS_SUGGESTED, involving)
        .order_by(EntitySuggestion.score.desc(), EntitySuggestion.id)
    )
    candidates = result.all()
    matches = await cross.matching_methods(session, [row for row, *_ in candidates], model_id)
    rows = [entry for entry in candidates if matches(entry[0])]
    if not rows:
        return {}
    linked = await linked_pairs(session, items=wanted, note_ok=note_ok)
    members = set(wanted)
    out: dict[Item, list[PendingSuggestion]] = {}
    for row, source_seen, target_seen in rows:
        if _row_pair(row) in linked:
            continue
        ends = ((row.source, row.target, target_seen), (row.target, row.source, source_seen))
        for end, other, other_seen in ends[:1] if row.source == row.target else ends:
            if end in members and other_seen:
                out.setdefault(end, []).append(PendingSuggestion(row.id, other, row.score, row.method))
    return out


# ---------------------------------------------------------------------------
# Accepting and dismissing
# ---------------------------------------------------------------------------


async def item_info(session: AsyncSession, item: Item) -> tuple[int, str]:
    """``(project id, ref)`` of an issue or page: ``ACME-12`` or ``wiki:ACME/slug``.

    Callers check item visibility before requesting the project and ref.
    A missing item is refused like a hidden one.
    """
    from specivo.core.exceptions import NotFoundError

    if item[0] == ITEM_ISSUE:
        issue = await session.get(Issue, item[1])
        if issue is None:
            raise NotFoundError("Item not found")
        return issue.project_id, issue.display_key
    row = (
        await session.execute(
            select(Wiki.project_id, WikiPage.slug, Project.key)
            .join(WikiPage, WikiPage.wiki_id == Wiki.id)
            .join(Project, Project.id == Wiki.project_id)
            .where(WikiPage.id == item[1])
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Item not found")
    from specivo.services.entity_link_types import wiki_ref

    return row.project_id, wiki_ref(row.key, row.slug)


# ---------------------------------------------------------------------------
# Queueing the computation
# ---------------------------------------------------------------------------


def dispatch_compute(
    *, project_id: int | None = None, items: Iterable[Item] | None = None, keyword_only: bool = False
) -> bool:
    """Queue ``compute_similar_links`` for a project or for *items*; never raises.

    Suggestions are hints: a dead broker only delays them until the nightly sweep.
    """
    payload = None if items is None else [[t, int(i)] for t, i in sorted(set(items))]
    if project_id is None and not payload:
        return False
    try:
        from specivo.tasks.link_suggestions import compute_similar_links

        kwargs: dict[str, Any] = {"project_id": project_id, "items": payload}
        if keyword_only:
            kwargs["keyword_only"] = True
        compute_similar_links.apply_async(kwargs=kwargs, retry=False)
    except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the caller
        logger.warning("Could not queue the suggested links computation: %s", describe_error(exc))
        return False
    return True
