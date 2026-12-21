"""Keep the search index in step with content, inside the writing transaction.

Every issue, wiki page, comment, attachment and decision has a ``search_sources`` row and
one or more ``search_chunks`` rows. Chunks need no embedding model: the
``trg_search_chunks_search_vector`` trigger fills their full-text vector, so a
chunk is keyword-searchable as soon as its transaction commits. Embeddings are
added later by the ``embed_search_sources`` Celery task.

The chunks are written from SQLAlchemy session events rather than from each
service, because every surface (web, REST, MCP, recurring generation, issue
move, git commit refs) changes content through ORM objects:

* ``after_flush`` looks at the issues, journals, wiki pages, wiki contents,
  attachments and decisions the flush wrote (``_TRACKED``), re-reads each affected source from the database
  and writes, replaces or deletes its chunks on the same connection. Only the
  chunks whose text changed are rewritten (matched by content hash; a chunk
  that only moved gets its new index), so unchanged chunks keep their
  embeddings.
* ``after_commit`` of the outermost transaction (not a released savepoint)
  queues one embedding task for the sources whose chunks were
  (re)written, once per source per transaction. A rollback queues nothing.

Paths that change rows with bulk ``UPDATE`` statements (soft-deleting a wiki
page's children, restoring pages) call :func:`sync_sources` themselves. A
session marked with :func:`defer_search_index` is skipped entirely; the import
pipeline uses it and indexes everything once at the end.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from operator import attrgetter
from typing import Any, cast

from sqlalchemy import (
    BigInteger,
    Integer,
    LargeBinary,
    Select,
    Table,
    and_,
    case,
    column,
    delete,
    event,
    insert,
    inspect,
    literal,
    or_,
    select,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from specivo.core.config import get_settings
from specivo.core.constants import SEARCH_EMBED_DEBOUNCE_SECONDS
from specivo.core.error_text import describe_error
from specivo.core.sql_ids import id_in
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.search import MODEL_BUILDING, EmbeddingModel, SearchChunk, SearchSource
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiContent, WikiPage
from specivo.schemas.search import SearchSourceType
from specivo.search import vectors
from specivo.services.chunk_diff import ChunkPlan, StoredChunk, chunk_hash, plan_chunks
from specivo.services.chunking_service import ChunkingService

logger = logging.getLogger(__name__)

SourceKey = tuple[str, int]

#: ``session.info`` key: when true, the session does not index anything.
DEFER_KEY = "search_index_deferred"
#: ``session.info`` key: sources whose chunks were written and await embedding.
_PENDING_KEY = "search_index_pending"
_KEYWORD_PENDING_KEY = "search_keyword_links_pending"
#: ``session.info`` key: cached answer to "is there a model to embed with?".
_EMBEDDABLE_KEY = "search_index_embeddable"

_ISSUE = SearchSourceType.ISSUE.value
_WIKI_PAGE = SearchSourceType.WIKI_PAGE.value
_JOURNAL = SearchSourceType.JOURNAL.value
_ATTACHMENT = SearchSourceType.ATTACHMENT.value
_DECISION = SearchSourceType.DECISION.value

# Attributes whose change alters a source's chunks. A journal's is_private flag
# is not here on purpose: search reads it live from ``journals``.
_ISSUE_ATTRS = ("subject", "description")
_JOURNAL_ATTRS = ("notes", "user_id", "api_key_id", "issue_id")
_WIKI_PAGE_ATTRS = ("title", "deleted_at", "wiki_id")
_ATTACHMENT_ATTRS = ("filename", "description", "file_metadata", "container_type", "container_id")
_DECISION_ATTRS = ("title", "statement", "rationale", "project_id")

_chunking = ChunkingService()
_sources = cast(Table, SearchSource.__table__)
_chunks = cast(Table, SearchChunk.__table__)


def defer_search_index(session: AsyncSession | Session) -> None:
    """Stop *session* from indexing; the caller indexes the content itself."""
    session.info[DEFER_KEY] = True


# ---------------------------------------------------------------------------
# Reading a source's current chunks from the database
# ---------------------------------------------------------------------------


def _attachment_project_id(conn: Connection, container_type: str, container_id: int) -> int | None:
    if container_type == "Issue":
        stmt = select(Issue.project_id).where(Issue.id == container_id)
    elif container_type == "WikiPage":
        # A page in the trash takes its attachments out of search with it.
        stmt = (
            select(Wiki.project_id)
            .join(WikiPage, WikiPage.wiki_id == Wiki.id)
            .where(WikiPage.id == container_id, WikiPage.deleted_at.is_(None))
        )
    elif container_type == "Journal":
        stmt = select(Issue.project_id).join(Journal, Journal.issue_id == Issue.id).where(Journal.id == container_id)
    else:
        return None
    return conn.execute(stmt).scalar_one_or_none()


def _comment_excluded(api_key_id: int | None, is_service_account: bool | None) -> bool:
    """Apply ``SEARCH_INDEX_COMMENTS`` and ``SEARCH_EXCLUDE_BOT_COMMENTS``."""
    settings = get_settings()
    if not settings.search_index_comments:
        return True
    return bool(settings.search_exclude_bot_comments and (api_key_id is not None or is_service_account))


def _issue_chunks(conn: Connection, entity_id: int) -> tuple[int, list[str]] | None:
    row = conn.execute(select(Issue.project_id, Issue.subject, Issue.description).where(Issue.id == entity_id)).first()
    if row is None:
        return None
    return row.project_id, _chunking.chunk_issue(row.subject, row.description)


def _wiki_page_chunks(conn: Connection, entity_id: int) -> tuple[int, list[str]] | None:
    page = conn.execute(
        select(WikiPage.title, WikiPage.deleted_at, Wiki.project_id)
        .join(Wiki, Wiki.id == WikiPage.wiki_id)
        .where(WikiPage.id == entity_id)
    ).first()
    if page is None or page.deleted_at is not None:
        return None
    text = conn.execute(
        select(WikiContent.text).where(WikiContent.page_id == entity_id).order_by(WikiContent.version.desc()).limit(1)
    ).scalar_one_or_none()
    return page.project_id, _chunking.chunk_wiki_page(page.title, text or "")


def _journal_chunks(conn: Connection, entity_id: int) -> tuple[int, list[str]] | None:
    note = conn.execute(
        select(Journal.notes, Journal.api_key_id, Issue.project_id, User.is_service_account)
        .join(Issue, Issue.id == Journal.issue_id)
        .outerjoin(User, User.id == Journal.user_id)
        .where(Journal.id == entity_id)
    ).first()
    if note is None or _comment_excluded(note.api_key_id, note.is_service_account):
        return None
    chunks = _chunking.chunk_journal(note.notes)
    return (note.project_id, chunks) if chunks else None


def _attachment_chunks(conn: Connection, entity_id: int) -> tuple[int, list[str]] | None:
    att = conn.execute(
        select(
            Attachment.filename,
            Attachment.description,
            Attachment.file_metadata.label("file_metadata"),
            Attachment.container_type,
            Attachment.container_id,
        ).where(Attachment.id == entity_id)
    ).first()
    if att is None:
        return None
    project_id = _attachment_project_id(conn, att.container_type, att.container_id)
    if project_id is None:
        return None
    meta = att.file_metadata or {}
    description = att.description
    ai_description = meta.get("ai_description")
    if ai_description:
        description = f"{description}\n\n{ai_description}" if description else ai_description
    chunks = _chunking.chunk_attachment(att.filename, description, extracted_text=meta.get("extracted_text"))
    return project_id, chunks


def _decision_chunks(conn: Connection, entity_id: int) -> tuple[int, list[str]] | None:
    """A decision's title, statement and rationale. Its status is read live by search, never indexed."""
    row = conn.execute(
        select(Decision.project_id, Decision.title, Decision.statement, Decision.rationale).where(
            Decision.id == entity_id
        )
    ).first()
    if row is None:
        return None
    return row.project_id, _chunking.chunk_decision(row.title, row.statement, row.rationale)


#: How each source type reads its chunks.
_CHUNK_READERS: dict[str, Callable[[Connection, int], tuple[int, list[str]] | None]] = {
    _ISSUE: _issue_chunks,
    _WIKI_PAGE: _wiki_page_chunks,
    _JOURNAL: _journal_chunks,
    _ATTACHMENT: _attachment_chunks,
    _DECISION: _decision_chunks,
}


def load_source_chunks(conn: Connection, source_type: str, entity_id: int) -> tuple[int, list[str]] | None:
    """Return ``(project_id, chunks)`` for a source, or None when it must not be indexed.

    None covers a deleted entity, a soft-deleted wiki page, a comment the
    comment settings exclude, and an attachment whose container is gone or is
    a wiki page in the trash.
    """
    reader = _CHUNK_READERS.get(source_type)
    if reader is None:
        raise ValueError(f"Unknown search source type {source_type!r}")
    return reader(conn, entity_id)


# ---------------------------------------------------------------------------
# Writing chunks
# ---------------------------------------------------------------------------


def _stored_chunks(conn: Connection, source_id: int) -> list[StoredChunk]:
    """Lock the source's chunks and return them with their hashes.

    All of them ``FOR UPDATE`` in one statement, in id order, before the plan
    deletes or moves any: an embedding writer holds the chunks it embeds
    ``FOR SHARE`` in the same order (``embedding_service._still_there``), so
    the two wait on each other in one direction only. Locking them in the
    plan's order (deleted ids, then moved ones by new index) could close a
    cycle with an embedding in flight.

    A chunk written before hashes were stored is hashed from its text.
    """
    rows = conn.execute(
        select(
            _chunks.c.id,
            _chunks.c.chunk_index,
            _chunks.c.content_hash,
            case((_chunks.c.content_hash.is_(None), _chunks.c.content)).label("content"),
        )
        .where(_chunks.c.source_id == source_id)
        .order_by(_chunks.c.id)
        .with_for_update()
    ).all()
    return [
        StoredChunk(row.id, row.chunk_index, row.content_hash, True)
        if row.content_hash is not None
        else StoredChunk(row.id, row.chunk_index, chunk_hash(row.content or ""), False)
        for row in rows
    ]


def _lock_source(conn: Connection, source_type: str, entity_id: int, project_id: int) -> tuple[int, int | None]:
    """Create the source row, or lock the existing one; ``(source id, its project before)``.

    The project is None for a new source. A source another transaction
    deletes between the insert and the lock is inserted again (once). The lock (``FOR NO KEY UPDATE``,
    which inserts of chunks referencing the source do not wait on) makes two
    transactions writing the same source take turns: the second reads the
    chunks the first committed and diffs against them.
    """
    for _attempt in range(2):
        source_id = conn.execute(
            pg_insert(_sources)
            .values(source_type=source_type, entity_id=entity_id, project_id=project_id)
            .on_conflict_do_nothing(index_elements=["source_type", "entity_id"])
            .returning(_sources.c.id)
        ).scalar_one_or_none()
        if source_id is not None:
            return source_id, None
        row = conn.execute(
            select(_sources.c.id, _sources.c.project_id)
            .where(_sources.c.source_type == source_type, _sources.c.entity_id == entity_id)
            .with_for_update(key_share=True)
        ).first()
        if row is not None:
            return row.id, row.project_id
        # Deleted by another transaction between the insert and the lock: insert again.
    raise RuntimeError(f"search source {source_type} {entity_id} keeps disappearing")


def _apply_plan(
    conn: Connection, source_type: str, entity_id: int, source_id: int, project_id: int, plan: ChunkPlan
) -> None:
    """Write *plan* on chunks :func:`_stored_chunks` locked: delete, update in one statement, then insert.

    The update gives moved chunks their new index and stores the hashes that
    were missing. ``uq_search_chunk`` is checked at the end of each statement
    (deferrable, initially immediate), so moves that swap or shift indexes
    pass. A moved chunk is cheaper than a rewritten one but not free: it is a
    new row version with new entries in every index of ``search_chunks``
    (the full-text GIN index included), and the statement trigger that keeps
    the embeddings' project runs (and finds nothing to change).
    """
    if plan.deleted:
        # Cascades to the deleted chunks' embeddings.
        conn.execute(delete(_chunks).where(id_in(_chunks.c.id, plan.deleted)))
    if plan.updated:
        rows = values(
            column("id", BigInteger), column("chunk_index", Integer), column("content_hash", LargeBinary), name="moves"
        ).data(plan.updated)
        conn.execute(
            update(_chunks)
            .where(_chunks.c.id == rows.c.id, _chunks.c.source_id == source_id)
            .values(chunk_index=rows.c.chunk_index, content_hash=rows.c.content_hash)
        )
    if plan.inserted:
        conn.execute(
            insert(_chunks),
            [
                {
                    "source_id": source_id,
                    "chunk_index": idx,
                    "content": text,
                    "content_hash": digest,
                    # The chunk FTS trigger sets these from the source as well.
                    "project_id": project_id,
                    "source_type": source_type,
                    "metadata_json": {"source_type": source_type, "entity_id": entity_id, "project_id": project_id},
                }
                for idx, text, digest in plan.inserted
            ],
        )


def write_source_chunks(conn: Connection, source_type: str, entity_id: int, project_id: int, chunks: list[str]) -> bool:
    """Make the source's chunks equal *chunks*; True when chunk texts were added or removed.

    Only what changed is written (:func:`plan_chunks`): an unchanged chunk is
    not touched (except once, to store a hash it lacks), so its row, full-text
    vector and embeddings of every model stay, and no dead tuple is left in the
    vector index. A moved chunk only gets its new index (see
    :func:`_apply_plan` for what that costs). A changed chunk is a new row,
    embedded again. A changed project is applied in place, and the
    chunks' full-text vectors are rebuilt for its search language.
    """
    if not chunks:
        remove_source(conn, source_type, entity_id)
        return False

    source_id, old_project_id = _lock_source(conn, source_type, entity_id, project_id)
    stored: list[StoredChunk] = []
    if old_project_id is not None:
        if old_project_id != project_id:
            _rescope_sources(conn, [source_id], project_id)
        stored = _stored_chunks(conn, source_id)
    plan = plan_chunks(stored, chunks)
    _apply_plan(conn, source_type, entity_id, source_id, project_id, plan)
    return plan.content_changed


def remove_source(conn: Connection, source_type: str, entity_id: int) -> None:
    """Delete a source with its chunks and embeddings."""
    conn.execute(delete(_sources).where(_sources.c.source_type == source_type, _sources.c.entity_id == entity_id))


def _rescope_sources(conn: Connection, source_ids: list[int], project_id: int) -> None:
    """Move sources to *project_id* with their document vectors, re-running the chunk FTS trigger for its language."""
    if not source_ids:
        return
    # The sources first, then their chunks, as a chunk writer does (_lock_source, then the chunks).
    # The chunks FOR NO KEY UPDATE in id order: an embedding writer holds its chunks FOR SHARE,
    # taken in the same order (embedding_service._still_there), so neither waits on the other in a cycle.
    _lock_sources(conn, select(_sources.c.id).where(id_in(_sources.c.id, source_ids)))
    conn.execute(
        select(_chunks.c.id)
        .where(id_in(_chunks.c.source_id, source_ids))
        .order_by(_chunks.c.id)
        .with_for_update(key_share=True)
    )
    conn.execute(update(_sources).where(id_in(_sources.c.id, source_ids)).values(project_id=project_id))
    vectors.rescope_entity_vectors(conn, source_ids, project_id)
    conn.execute(
        update(_chunks)
        .where(id_in(_chunks.c.source_id, source_ids))
        .values(
            # Assigning content fires the trigger (BEFORE UPDATE OF content).
            content=_chunks.c.content,
            metadata_json=_chunks.c.metadata_json.op("||")(literal({"project_id": project_id}, type_=JSONB)),
        )
    )


def lock_moving_chunks(conn: Connection, issue_ids: list[int], keys: Iterable[SourceKey] = ()) -> None:
    """Lock the sources of *keys* and of moving issues (with their comments and attachments), then those chunks.

    Sources in one statement in id order, then the moving chunks in id order.
    A flush writes several sources in separate statements; taking all their
    locks first, in the order every writer takes them (sources by id, then
    chunks by id, as an embedding writer does: ``embedding_service._still_there``),
    keeps two writers from waiting on each other in a cycle.
    """
    conditions = []
    key_list = sorted(set(keys))
    if key_list:
        conditions.append(tuple_(_sources.c.source_type, _sources.c.entity_id).in_(key_list))
    moving = _moving_sources(issue_ids) if issue_ids else None
    if moving is not None:
        conditions.append(_sources.c.id.in_(moving))
    if not conditions:
        return
    _lock_sources(conn, select(_sources.c.id).where(or_(*conditions)))
    if moving is not None:
        conn.execute(
            select(_chunks.c.id)
            .where(_chunks.c.source_id.in_(moving))
            .order_by(_chunks.c.id)
            .with_for_update(key_share=True)
        )


def _moving_sources(issue_ids: list[int]) -> Select[Any]:
    """The ids of the sources of *issue_ids* and of their comments and attachments."""
    journal_ids = select(Journal.id).where(id_in(Journal.issue_id, issue_ids))
    attachment_ids = select(Attachment.id).where(
        or_(
            and_(Attachment.container_type == "Issue", id_in(Attachment.container_id, issue_ids)),
            and_(Attachment.container_type == "Journal", Attachment.container_id.in_(journal_ids)),
        )
    )
    return select(_sources.c.id).where(
        or_(
            and_(_sources.c.source_type == _ISSUE, id_in(_sources.c.entity_id, issue_ids)),
            and_(_sources.c.source_type == _JOURNAL, _sources.c.entity_id.in_(journal_ids)),
            and_(_sources.c.source_type == _ATTACHMENT, _sources.c.entity_id.in_(attachment_ids)),
        )
    )


def _lock_sources(conn: Connection, source_ids: Select[Any]) -> None:
    """Lock the search sources selected by *source_ids* FOR NO KEY UPDATE, in id order (see :func:`_lock_source`)."""
    conn.execute(
        select(_sources.c.id)
        .where(_sources.c.id.in_(source_ids))
        .order_by(_sources.c.id)
        .with_for_update(key_share=True)
    )


def rescope_issue_children(conn: Connection, issue_id: int, project_id: int) -> None:
    """Move the comment and attachment sources of an issue to its new project."""
    journal_ids = select(Journal.id).where(Journal.issue_id == issue_id)
    attachment_ids = select(Attachment.id).where(
        or_(
            and_(Attachment.container_type == "Issue", Attachment.container_id == issue_id),
            and_(Attachment.container_type == "Journal", Attachment.container_id.in_(journal_ids)),
        )
    )
    source_ids = list(
        conn.execute(
            select(_sources.c.id).where(
                _sources.c.project_id != project_id,
                or_(
                    and_(_sources.c.source_type == _JOURNAL, _sources.c.entity_id.in_(journal_ids)),
                    and_(_sources.c.source_type == _ATTACHMENT, _sources.c.entity_id.in_(attachment_ids)),
                ),
            )
        ).scalars()
    )
    _rescope_sources(conn, source_ids, project_id)


def remove_issue_children(conn: Connection, issue_id: int, project_id: int) -> None:
    """Drop the sources left behind by a deleted issue.

    Its journals are removed by the database's cascade, so their sources are
    found as orphans within the issue's project.
    """
    conn.execute(
        delete(_sources).where(
            _sources.c.source_type == _JOURNAL,
            _sources.c.project_id == project_id,
            ~select(Journal.id).where(Journal.id == _sources.c.entity_id).exists(),
        )
    )
    conn.execute(
        delete(_sources).where(
            _sources.c.source_type == _ATTACHMENT,
            _sources.c.entity_id.in_(
                select(Attachment.id).where(Attachment.container_type == "Issue", Attachment.container_id == issue_id)
            ),
        )
    )


def sync_source(conn: Connection, source_type: str, entity_id: int) -> bool:
    """Bring one source's chunks in line with the database; True when new chunks need embedding."""
    loaded = load_source_chunks(conn, source_type, entity_id)
    if loaded is None:
        remove_source(conn, source_type, entity_id)
        return False
    project_id, chunks = loaded
    return write_source_chunks(conn, source_type, entity_id, project_id, chunks)


def sync_source_isolated(conn: Connection, source_type: str, entity_id: int) -> bool:
    """:func:`sync_source` in a savepoint, so a failure leaves the transaction usable."""
    with conn.begin_nested():
        return sync_source(conn, source_type, entity_id)


# ---------------------------------------------------------------------------
# Session plumbing
# ---------------------------------------------------------------------------


def _embeddable(session: Session, conn: Connection) -> bool:
    """Whether a model new chunks are embedded with (the default, or one being built) can run here.

    Cached for the session's lifetime. Only whether the files are present: the
    embeddings worker checks their fingerprint before it embeds.
    """
    cached = session.info.get(_EMBEDDABLE_KEY)
    if cached is not None:
        return bool(cached)
    from specivo.services.embedding_service import is_provider_usable

    rows = conn.execute(
        select(EmbeddingModel.provider, EmbeddingModel.model_name).where(
            or_(EmbeddingModel.is_default.is_(True), EmbeddingModel.state == MODEL_BUILDING)
        )
    ).all()
    usable = any(is_provider_usable(row.provider, row.model_name) for row in rows)
    session.info[_EMBEDDABLE_KEY] = usable
    return usable


def _sync_in_session(
    session: Session,
    keys: Iterable[SourceKey],
    rescopes: Iterable[tuple[int, int]] = (),
    deleted_issues: Iterable[tuple[int, int]] = (),
    trashed_pages: Iterable[int] = (),
) -> None:
    """Sync *keys* on the session's connection, each in its own savepoint.

    The attachments of *trashed_pages* are synced too. A failure is logged and
    leaves that source as it was; it never fails the write that triggered it.
    """
    conn = session.connection()
    pending: set[SourceKey] = session.info.setdefault(_PENDING_KEY, set())
    keys = set(keys)
    page_ids = sorted(set(trashed_pages))
    if page_ids:
        attachment_ids = conn.execute(
            select(Attachment.id).where(
                Attachment.container_type == "WikiPage", id_in(Attachment.container_id, page_ids)
            )
        ).scalars()
        keys.update((_ATTACHMENT, attachment_id) for attachment_id in attachment_ids)

    rescopes = list(rescopes)
    # The existing sources this flush writes, all at once in id order, before any of them.
    moving = sorted({issue_id for issue_id, _project_id in rescopes})
    _guarded(conn, "search sources", len(keys), lambda: lock_moving_chunks(conn, moving, keys))
    for issue_id, project_id in deleted_issues:
        _guarded(conn, _ISSUE, issue_id, lambda i=issue_id, p=project_id: remove_issue_children(conn, i, p))
    for issue_id, project_id in rescopes:
        _guarded(conn, _ISSUE, issue_id, lambda i=issue_id, p=project_id: rescope_issue_children(conn, i, p))

    keyword_keys: set[SourceKey] = set()
    for source_type, entity_id in sorted(keys):
        changed = _guarded(conn, source_type, entity_id, lambda t=source_type, e=entity_id: sync_source(conn, t, e))
        if changed and source_type in (_ISSUE, _WIKI_PAGE):
            keyword_keys.add((source_type, entity_id))
        if changed and _embeddable(session, conn):
            pending.add((source_type, entity_id))

    if keyword_keys:
        eligible = _guarded(
            conn, "keyword suggestions", len(keyword_keys), lambda: _keyword_sources(conn, keyword_keys)
        )
        session.info.setdefault(_KEYWORD_PENDING_KEY, set()).difference_update(keyword_keys)
        session.info[_KEYWORD_PENDING_KEY].update(eligible or ())


def _keyword_sources(conn: Connection, keys: set[SourceKey]) -> set[SourceKey]:
    from specivo.services.link_suggestion_policy import suggestion_mode

    rows = conn.execute(
        select(SearchSource.source_type, SearchSource.entity_id, Project.settings)
        .join(Project, Project.id == SearchSource.project_id)
        .where(tuple_(SearchSource.source_type, SearchSource.entity_id).in_(sorted(keys)))
    )
    return {(kind, ident) for kind, ident, settings in rows if suggestion_mode(settings) in ("auto", "keyword")}


def _guarded(conn: Connection, source_type: str, entity_id: int, work: Any) -> Any:
    try:
        with conn.begin_nested():
            return work()
    except Exception as exc:  # indexing must never fail the content write
        logger.warning("Search indexing failed for %s %d: %s", source_type, entity_id, describe_error(exc))
        logger.debug("Search indexing failure for %s %d", source_type, entity_id, exc_info=True)
        return None


def _changed(obj: object, attrs: tuple[str, ...]) -> bool:
    state = inspect(obj)
    if state is None:
        return False
    return any(state.attrs[name].history.has_changes() for name in attrs)


@dataclass(slots=True)
class _Collected:
    """What one flush changed for search: the sources to sync, and the follow-ups some changes need."""

    keys: set[SourceKey] = field(default_factory=set)
    rescopes: list[tuple[int, int]] = field(default_factory=list)
    deleted_issues: list[tuple[int, int]] = field(default_factory=list)
    trashed_pages: set[int] = field(default_factory=set)


def _issue_dirty(obj: Issue, out: _Collected) -> None:
    if _changed(obj, ("project_id",)):
        out.rescopes.append((obj.id, obj.project_id))


def _issue_deleted(obj: Issue, out: _Collected) -> None:
    out.deleted_issues.append((obj.id, obj.project_id))


def _page_dirty(obj: WikiPage, out: _Collected) -> None:
    if _changed(obj, ("deleted_at",)):
        out.trashed_pages.add(obj.id)


def _page_deleted(obj: WikiPage, out: _Collected) -> None:
    out.trashed_pages.add(obj.id)


@dataclass(frozen=True, slots=True)
class _Tracked:
    """How the rows of one model feed one source type.

    ``entity`` gives the source's entity id from the row; ``attrs`` are the
    attributes whose change rewrites the source's chunks (a new or deleted row
    always does); ``on_dirty`` / ``on_deleted`` record the follow-ups of a
    change that does (a moved issue, a page into or out of the trash).
    """

    source_type: str
    attrs: tuple[str, ...]
    entity: Callable[[Any], int] = attrgetter("id")
    on_dirty: Callable[[Any, _Collected], None] | None = None
    on_deleted: Callable[[Any, _Collected], None] | None = None


#: The models whose rows are search sources (or hold a source's text), and how.
_TRACKED: dict[type, _Tracked] = {
    Issue: _Tracked(_ISSUE, ("project_id", *_ISSUE_ATTRS), on_dirty=_issue_dirty, on_deleted=_issue_deleted),
    Journal: _Tracked(_JOURNAL, _JOURNAL_ATTRS),
    WikiContent: _Tracked(_WIKI_PAGE, ("text", "page_id"), entity=attrgetter("page_id")),
    WikiPage: _Tracked(_WIKI_PAGE, _WIKI_PAGE_ATTRS, on_dirty=_page_dirty, on_deleted=_page_deleted),
    Attachment: _Tracked(_ATTACHMENT, _ATTACHMENT_ATTRS),
    Decision: _Tracked(_DECISION, _DECISION_ATTRS),
}


def _tracked(obj: object) -> _Tracked | None:
    if isinstance(obj, Attachment) and obj.container_type == MEETING_CONTAINER:
        return None
    for cls in type(obj).__mro__:
        tracked = _TRACKED.get(cls)
        if tracked is not None:
            return tracked
    return None


def _collect(session: Session) -> _Collected:
    """Find the sources a flush touched, from the session's pre-flush state.

    Also returns the issues moved or deleted, and the wiki pages moved to or
    from the trash, or deleted, whose comments and attachments must follow.
    """
    out = _Collected()
    for obj in session.new:
        tracked = _tracked(obj)
        if tracked is not None:
            out.keys.add((tracked.source_type, tracked.entity(obj)))
    for obj in session.dirty:
        tracked = _tracked(obj)
        if tracked is not None and _changed(obj, tracked.attrs):
            out.keys.add((tracked.source_type, tracked.entity(obj)))
            if tracked.on_dirty is not None:
                tracked.on_dirty(obj, out)
    for obj in session.deleted:
        tracked = _tracked(obj)
        if tracked is not None:
            out.keys.add((tracked.source_type, tracked.entity(obj)))
            if tracked.on_deleted is not None:
                tracked.on_deleted(obj, out)
    return out


@event.listens_for(Session, "after_flush")
def _after_flush(session: Session, _flush_context: Any) -> None:
    if session.info.get(DEFER_KEY):
        return
    found = _collect(session)
    if found.keys:
        _sync_in_session(session, found.keys, found.rescopes, found.deleted_issues, found.trashed_pages)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        # A savepoint was released: nothing is committed yet.
        return
    session.info.pop(_EMBEDDABLE_KEY, None)
    pending: set[SourceKey] | None = session.info.pop(_PENDING_KEY, None)
    if pending:
        dispatch_embedding(pending)
    keyword_pending = session.info.pop(_KEYWORD_PENDING_KEY, None)
    if keyword_pending:
        from specivo.services.link_suggestion_service import dispatch_compute

        dispatch_compute(items=keyword_pending, keyword_only=True)


@event.listens_for(Session, "after_soft_rollback")
def _after_soft_rollback(session: Session, previous_transaction: Any) -> None:
    # Only the outermost rollback discards the work; a rolled-back savepoint's
    # sources are re-read by the task, which skips anything no longer there.
    if previous_transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)
        session.info.pop(_KEYWORD_PENDING_KEY, None)
        session.info.pop(_EMBEDDABLE_KEY, None)


def dispatch_embedding(sources: Iterable[SourceKey]) -> bool:
    """Queue one embedding task for *sources*; never raises.

    The short countdown coalesces a burst of edits: the task reads the chunks
    as they are when it runs, and the tasks queued by later edits then find
    nothing left to embed.
    """
    payload = [[source_type, entity_id] for source_type, entity_id in sorted(set(sources))]
    if not payload:
        return False
    try:
        from specivo.tasks.embeddings import embed_search_sources

        embed_search_sources.apply_async(args=[payload], countdown=SEARCH_EMBED_DEBOUNCE_SECONDS, retry=False)
    except Exception as exc:  # a dead broker must not fail the request
        logger.warning(
            "Could not queue embedding for %d search source(s) (%s); the backfill will catch up: %s",
            len(payload),
            ", ".join(f"{t} {i}" for t, i in payload[:5]),
            describe_error(exc),
        )
        logger.debug("Embedding dispatch failure", exc_info=True)
        return False
    return True


async def sync_sources(session: AsyncSession, keys: Iterable[SourceKey]) -> None:
    """Sync sources changed by bulk statements the session events cannot see.

    The attachments of the wiki pages among *keys* are synced too, since a bulk
    move to or from the trash takes them in or out of search.
    """
    if session.info.get(DEFER_KEY):
        return
    key_list = [(str(t), int(i)) for t, i in keys]
    pages = [entity_id for source_type, entity_id in key_list if source_type == _WIKI_PAGE]
    if key_list:
        await session.run_sync(lambda s: _sync_in_session(s, key_list, trashed_pages=pages))
