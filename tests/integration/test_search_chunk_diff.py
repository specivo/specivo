"""Re-indexing writes only the chunks whose text changed.

An edit diffs the new chunks of a source against the stored ones by content
hash (``chunk_diff.plan_chunks``): unchanged chunks keep their row,
full-text vector and embeddings untouched (same ``ctid`` and ``xmin``, so no
dead tuple in the vector index), moved ones only change ``chunk_index``, and
only new or changed text is inserted and embedded. Search returns the same as
after a full rebuild of the source.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.services import search_index_service
from specivo.services.embedding_service import EmbeddingService
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.search_service import SearchService
from specivo.services.wiki_service import WikiService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory
from tests.integration.vector_storage import ensure_storage

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_wiki = WikiService()
_embedder = EmbeddingService()
_search = SearchService()

_WORDS = (
    "harbour",
    "lantern",
    "orchard",
    "granite",
    "meadow",
    "compass",
    "glacier",
    "violet",
    "canyon",
    "pepper",
    "falcon",
    "willow",
)


def _section(n: int, extra: str = "") -> str:
    """A section of about 1,000 characters: two never share a chunk (the limit is 1,500)."""
    word = _WORDS[n % len(_WORDS)]
    body = " ".join(f"The {word} note {n} line {i} covers routine checks." for i in range(20))
    return f"## Part {n} {word}\n\n{body}{extra}"


def _page_text(parts: list[int], edits: dict[int, str] | None = None) -> str:
    edits = edits or {}
    return "\n\n".join(_section(n, edits.get(n, "")) for n in parts)


@pytest.fixture(autouse=True)
def _no_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search_index_service, "dispatch_embedding", lambda _sources: True)


@pytest_asyncio.fixture
async def mock_model(db_session: AsyncSession) -> EmbeddingModel:
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    model = EmbeddingModel(name="diff-mock", provider="mock", model_name="mock-32", dimensions=32, is_default=True)
    db_session.add(model)
    await db_session.commit()
    await ensure_storage(db_session, model)
    return model


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> SimpleNamespace:
    status = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Normal", is_default=True, position=2)
    project = ProjectFactory.build(key="CHDF", name="Chunk Diff", is_public=True)
    admin = AdminUserFactory.build(login="chdf_admin", status="active")
    db_session.add_all([tracker, priority, project, admin])
    await db_session.flush()
    from specivo.models.project import EnabledModule

    db_session.add(EnabledModule(project_id=project.id, name="wiki"))
    await db_session.commit()
    return SimpleNamespace(project=project, admin=admin, tracker=tracker)


async def _rows(db: AsyncSession, source_type: str, entity_id: int) -> list[tuple]:
    """``(chunk_index, chunk id, ctid, xmin, content)`` of a source's chunks."""
    result = await db.execute(
        text(
            "SELECT c.chunk_index, c.id, c.ctid::text, c.xmin::text, c.content FROM search_chunks c"
            " JOIN search_sources s ON s.id = c.source_id"
            " WHERE s.source_type = :t AND s.entity_id = :e ORDER BY c.chunk_index"
        ),
        {"t": source_type, "e": entity_id},
    )
    return [tuple(row) for row in result.all()]


async def _embedding_rows(db: AsyncSession, source_type: str, entity_id: int) -> dict[int, tuple]:
    """Chunk id -> ``(ctid, xmin)`` of its embedding rows."""
    result = await db.execute(
        text(
            "SELECT e.chunk_id, e.ctid::text, e.xmin::text FROM chunk_embeddings e"
            " JOIN search_chunks c ON c.id = e.chunk_id JOIN search_sources s ON s.id = c.source_id"
            " WHERE s.source_type = :t AND s.entity_id = :e"
        ),
        {"t": source_type, "e": entity_id},
    )
    return {row[0]: (row[1], row[2]) for row in result.all()}


async def _embed(db: AsyncSession, source_type: str, entity_id: int) -> int:
    count = await _embedder.embed_pending(db, [(source_type, entity_id)])
    await db.commit()
    return count


async def _long_page(db: AsyncSession, world: SimpleNamespace, parts: list[int]):
    page, _ = await _wiki.create_page(db, world.project.id, "Field Manual", _page_text(parts), world.admin)
    await db.commit()
    return page


async def _edit(db: AsyncSession, world: SimpleNamespace, page, new_text: str):
    page, _ = await _wiki.update_page(db, page.id, new_text, world.admin, page.lock_version)
    await db.commit()
    return page


class TestWikiPageEdits:
    async def test_unchanged_text_writes_nothing(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, list(range(8)))
        assert await _embed(db_session, "wiki_page", page.id) == 8
        before, emb_before = (
            await _rows(db_session, "wiki_page", page.id),
            await _embedding_rows(db_session, "wiki_page", page.id),
        )

        # A new version with the same text (an edit comment only, say).
        await _edit(db_session, world, page, _page_text(list(range(8))))

        assert await _rows(db_session, "wiki_page", page.id) == before
        assert await _embedding_rows(db_session, "wiki_page", page.id) == emb_before
        assert await _embed(db_session, "wiki_page", page.id) == 0

    async def test_one_paragraph_edit_reembeds_only_its_chunk(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, list(range(10)))
        await _embed(db_session, "wiki_page", page.id)
        before = await _rows(db_session, "wiki_page", page.id)
        emb_before = await _embedding_rows(db_session, "wiki_page", page.id)

        await _edit(db_session, world, page, _page_text(list(range(10)), {4: " One more check."}))

        after = await _rows(db_session, "wiki_page", page.id)
        assert len(after) == 10
        changed = [idx for idx, (old, new) in enumerate(zip(before, after, strict=True)) if old != new]
        assert changed == [4]
        assert after[4][1] != before[4][1]
        assert after[4][4].endswith("One more check.")
        emb_after = await _embedding_rows(db_session, "wiki_page", page.id)
        assert {k: v for k, v in emb_after.items() if k != before[4][1]} == {
            k: v for k, v in emb_before.items() if k != before[4][1]
        }
        assert await _embed(db_session, "wiki_page", page.id) == 1

    async def test_insertion_at_the_start_moves_the_old_chunks(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, [1, 2, 3, 4])
        await _embed(db_session, "wiki_page", page.id)
        before = await _rows(db_session, "wiki_page", page.id)
        emb_before = await _embedding_rows(db_session, "wiki_page", page.id)

        await _edit(db_session, world, page, _page_text([0, 1, 2, 3, 4]))

        after = await _rows(db_session, "wiki_page", page.id)
        assert [row[0] for row in after] == [0, 1, 2, 3, 4]
        # The old chunks kept their ids and text, one place down; their embeddings were not touched.
        assert [(row[1], row[4]) for row in after[1:]] == [(row[1], row[4]) for row in before]
        assert await _embedding_rows(db_session, "wiki_page", page.id) == emb_before
        assert await _embed(db_session, "wiki_page", page.id) == 1

    async def test_removed_section_deletes_only_its_chunk(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, [0, 1, 2, 3])
        await _embed(db_session, "wiki_page", page.id)
        before = await _rows(db_session, "wiki_page", page.id)
        emb_before = await _embedding_rows(db_session, "wiki_page", page.id)

        await _edit(db_session, world, page, _page_text([0, 2, 3]))

        after = await _rows(db_session, "wiki_page", page.id)
        assert [(row[0], row[1]) for row in after] == [(0, before[0][1]), (1, before[2][1]), (2, before[3][1])]
        assert after[0][2:4] == before[0][2:4]
        emb_after = await _embedding_rows(db_session, "wiki_page", page.id)
        assert emb_after == {k: v for k, v in emb_before.items() if k != before[1][1]}
        assert await _embed(db_session, "wiki_page", page.id) == 0

    async def test_reorder_rewrites_no_text(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, [0, 1, 2])
        await _embed(db_session, "wiki_page", page.id)
        before = {row[4]: row[1] for row in await _rows(db_session, "wiki_page", page.id)}
        emb_before = await _embedding_rows(db_session, "wiki_page", page.id)

        await _edit(db_session, world, page, _page_text([2, 1, 0]))

        after = await _rows(db_session, "wiki_page", page.id)
        assert {row[4]: row[1] for row in after} == before
        assert after[0][4].startswith("Field Manual\n\n## Part 2")
        assert await _embedding_rows(db_session, "wiki_page", page.id) == emb_before
        assert await _embed(db_session, "wiki_page", page.id) == 0

    async def test_chunks_written_before_hashes_are_diffed_by_text(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, [0, 1, 2])
        await db_session.execute(
            update(SearchChunk)
            .where(
                SearchChunk.source_id.in_(
                    SearchSource.__table__.select()
                    .with_only_columns(SearchSource.id)
                    .where(SearchSource.source_type == "wiki_page", SearchSource.entity_id == page.id)
                )
            )
            .values(content_hash=None)
        )
        await db_session.commit()
        before = await _rows(db_session, "wiki_page", page.id)

        page = await _edit(db_session, world, page, _page_text([0, 1, 2], {2: " Updated."}))

        after = await _rows(db_session, "wiki_page", page.id)
        assert [(r[0], r[1], r[4]) for r in after[:2]] == [(r[0], r[1], r[4]) for r in before[:2]]
        assert after[2][1] != before[2][1]
        # The kept chunks got their hash stored once; the next save of the same text writes nothing.
        hashes = await db_session.execute(
            text(
                "SELECT count(*) FROM search_chunks c JOIN search_sources s ON s.id = c.source_id"
                " WHERE s.source_type = 'wiki_page' AND s.entity_id = :e AND c.content_hash IS NULL"
            ),
            {"e": page.id},
        )
        assert hashes.scalar_one() == 0
        await _edit(db_session, world, page, _page_text([0, 1, 2], {2: " Updated."}))
        assert await _rows(db_session, "wiki_page", page.id) == after


class TestSameResultsAsAFullRebuild:
    @staticmethod
    async def _snapshot(db: AsyncSession, page_id: int) -> list[tuple]:
        result = await db.execute(
            text(
                "SELECT c.chunk_index, c.content, c.content_hash, c.search_vector::text, c.metadata_json::text,"
                " c.project_id, c.source_type, e.embedding::text, e.project_id"
                " FROM search_chunks c JOIN search_sources s ON s.id = c.source_id"
                " LEFT JOIN chunk_embeddings e ON e.chunk_id = c.id"
                " WHERE s.source_type = 'wiki_page' AND s.entity_id = :e ORDER BY c.chunk_index"
            ),
            {"e": page_id},
        )
        return [tuple(row) for row in result.all()]

    async def _results(self, db: AsyncSession, world: SimpleNamespace) -> tuple:
        keyword, _total, _counts = await _search.search(db, "glacier", world.admin, scope="wiki")
        semantic, _stotal, _ = await _search.semantic_search(db, "glacier note checks", world.admin, limit=20)
        return [(r.result_type, r.id) for r in keyword], [(r.result_type, r.id, r.score) for r in semantic]

    async def test_diff_and_full_rebuild_agree(self, db_session, world, mock_model) -> None:
        page = await _long_page(db_session, world, [1, 2, 3, 4, 5, 6])
        await _embed(db_session, "wiki_page", page.id)
        # Insert early, change one, drop one, swap two.
        await _edit(db_session, world, page, _page_text([0, 1, 2, 4, 3, 6], {2: " Glacier walk added."}))
        await _embed(db_session, "wiki_page", page.id)
        diffed = await self._snapshot(db_session, page.id)
        diffed_results = await self._results(db_session, world)

        def _rebuild(session) -> None:
            conn = session.connection()
            search_index_service.remove_source(conn, "wiki_page", page.id)
            search_index_service.sync_source(conn, "wiki_page", page.id)

        await db_session.run_sync(_rebuild)
        await _embed(db_session, "wiki_page", page.id)

        assert await self._snapshot(db_session, page.id) == diffed
        assert await self._results(db_session, world) == diffed_results
        assert ("wiki", page.id) in diffed_results[0]


class TestOtherSourceTypes:
    async def test_issue_edit_replaces_its_chunk_and_an_unrelated_change_writes_nothing(
        self, db_session, world, mock_model
    ) -> None:
        issue = await IssueService().create(
            db_session,
            world.project,
            IssueCreate(project_key=world.project.key, tracker_id=world.tracker.id, subject="Pump", description="Old"),
            world.admin,
        )
        await db_session.commit()
        await _embed(db_session, "issue", issue.id)
        before = await _rows(db_session, "issue", issue.id)

        await IssueService().update(
            db_session, issue, IssueUpdate(lock_version=issue.lock_version, done_ratio=50), world.admin
        )
        await db_session.commit()
        assert await _rows(db_session, "issue", issue.id) == before

        await IssueService().update(
            db_session, issue, IssueUpdate(lock_version=issue.lock_version, description="New"), world.admin
        )
        await db_session.commit()
        after = await _rows(db_session, "issue", issue.id)
        assert after[0][1] != before[0][1]
        assert after[0][4] == "Pump\n\nNew"
        assert await _embed(db_session, "issue", issue.id) == 1

    async def test_comment_saved_with_the_same_text_writes_nothing(self, db_session, world, mock_model) -> None:
        issue = await IssueService().create(
            db_session,
            world.project,
            IssueCreate(project_key=world.project.key, tracker_id=world.tracker.id, subject="Valve"),
            world.admin,
        )
        await db_session.commit()
        note = "The valve was inspected and the seal replaced before the evening shift."
        journal = await JournalService().add_comment(db_session, issue, world.admin, note)
        await db_session.commit()
        before = await _rows(db_session, "journal", journal.id)
        assert [row[4] for row in before] == [note]

        journal.notes = note
        await search_index_service.sync_sources(db_session, [("journal", journal.id)])
        await db_session.commit()
        assert await _rows(db_session, "journal", journal.id) == before
