"""Journals, their details and search chunks have BIGINT keys, and ids past the INTEGER range work end to end.

- The catalogue: ``journals.id``, ``journal_details.id``, ``search_chunks.id``,
  their sequences, every column a foreign key points from at them, and the
  columns that hold a journal id without one (``search_sources.entity_id``,
  ``attachments.container_id``, ``import_id_map.target_id``) are ``bigint``,
  and the models say so.
- The life of a comment whose id, details and chunks are past ``2**31``: the
  sequences are set by hand (``setval`` is not transactional, so the module is
  ``serial`` and puts them back afterwards). The comment is added and read
  over REST, listed by the MCP tool, indexed for keyword and semantic search,
  reacted to, given a file, and deleted with everything that points at it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import BigInteger, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.mcp.tools.comments import _list_comments
from specivo.models.attachment import Attachment
from specivo.models.entity_link import EntityLink
from specivo.models.import_id_map import ImportIdMapping
from specivo.models.journal import Journal, JournalDetail
from specivo.models.notification import Notification
from specivo.models.reaction import Mention, Reaction
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.models.vectors import ChunkEmbedding
from specivo.services import attachment_service
from specivo.services.search_service import SearchService
from specivo.tasks.embeddings import embed_search_sources
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.integration.vector_storage import ensure_storage

pytestmark = [
    pytest.mark.vector_storage,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine"),
]

_INT4_MAX = 2**31 - 1
#: Where the hand-set sequences start, well past INTEGER.
_HIGH = 2**31 + 1_000
_SEQUENCES = ("journals_id_seq", "journal_details_id_seq", "search_chunks_id_seq")
_WIDE_COLUMNS = {
    ("journals", "id"),
    ("journal_details", "id"),
    ("search_chunks", "id"),
    # Hold a journal id without a foreign key.
    ("search_sources", "entity_id"),
    ("attachments", "container_id"),
    ("import_id_map", "target_id"),
}


# ---------------------------------------------------------------------------
# The catalogue and the models
# ---------------------------------------------------------------------------


async def test_the_keys_and_every_column_referencing_them_are_bigint(db_session: AsyncSession) -> None:
    referencing = (
        await db_session.execute(
            text(
                "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
                "WHERE c.contype = 'f' AND c.confrelid = ANY(ARRAY['journals', 'journal_details', "
                "'search_chunks']::regclass[])"
            )
        )
    ).all()
    columns = _WIDE_COLUMNS | {(str(table), str(column)) for table, column in referencing}
    # The scan found the references the migration widens (not an empty list that passes by itself).
    assert {("journal_details", "journal_id"), ("reactions", "journal_id"), ("chunk_embeddings", "chunk_id")} <= columns
    types = {
        (str(table), str(column)): str(kind)
        for table, column, kind in (
            await db_session.execute(
                text(
                    "SELECT table_name, column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND (table_name, column_name) IN "
                    "(SELECT * FROM unnest(CAST(:tables AS text[]), CAST(:columns AS text[])))"
                ),
                {"tables": [t for t, _ in columns], "columns": [c for _, c in columns]},
            )
        ).all()
    }
    assert types == dict.fromkeys(columns, "bigint")

    sequences = dict(
        (
            await db_session.execute(
                text("SELECT sequencename, data_type::text FROM pg_sequences WHERE sequencename = ANY(:names)"),
                {"names": list(_SEQUENCES)},
            )
        ).all()
    )
    assert sequences == dict.fromkeys(_SEQUENCES, "bigint")


async def test_the_models_declare_the_keys_bigint() -> None:
    for column in (
        Journal.__table__.c.id,
        Journal.__table__.c.reply_to_id,
        JournalDetail.__table__.c.id,
        JournalDetail.__table__.c.journal_id,
        Reaction.__table__.c.journal_id,
        Mention.__table__.c.journal_id,
        Notification.__table__.c.journal_id,
        EntityLink.__table__.c.source_journal_id,
        SearchSource.__table__.c.entity_id,
        SearchChunk.__table__.c.id,
        ChunkEmbedding.__table__.c.chunk_id,
        Attachment.__table__.c.container_id,
        ImportIdMapping.__table__.c.target_id,
    ):
        assert isinstance(column.type, BigInteger), column


# ---------------------------------------------------------------------------
# A comment past the INTEGER range
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def high_sequences() -> AsyncIterator[None]:
    """The three sequences start past INTEGER for the test and are put back afterwards.

    ``setval`` is not transactional, so it runs on a connection of its own, which
    a failed test session cannot leave unusable: a sequence left past INTEGER
    would make every later downgrade below 0114 refuse.
    """
    engine = create_async_engine(os.environ["DATABASE_URL"], isolation_level="AUTOCOMMIT")
    saved = {}
    try:
        async with engine.connect() as conn:
            for name in _SEQUENCES:
                row = (await conn.execute(text(f"SELECT last_value, is_called FROM {name}"))).one()
                saved[name] = (int(row[0]), bool(row[1]))
                await conn.execute(text("SELECT setval(:name, :value)"), {"name": name, "value": _HIGH})
        yield
    finally:
        async with engine.connect() as conn:
            for name, (value, called) in saved.items():
                await conn.execute(
                    text("SELECT setval(:name, :value, :called)"), {"name": name, "value": value, "called": called}
                )
        await engine.dispose()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    monkeypatch.setattr(attachment_service, "_upload_dir", tmp_path)
    status = StatusFactory.build(name="BIG New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="BIG Bug", default_status_id=status.id)
    project = ProjectFactory.build(key="BIGK", name="Big keys", is_public=True)
    db_session.add_all([tracker, project, PriorityFactory.build(name="BIG Normal", is_default=True, position=2)])
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    model = EmbeddingModel(name="big-mock", provider="mock", model_name="mock-16", dimensions=16, is_default=True)
    db_session.add(model)
    await db_session.commit()
    await ensure_storage(db_session, model)

    # Embedding runs in the test's session, not through the broker.
    monkeypatch.setattr(embed_search_sources, "apply_async", lambda *_a, **_kw: None)

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr("specivo.tasks.embeddings.task_session", _session)
    return SimpleNamespace(tracker=tracker, project=project, model=model)


async def test_a_comment_past_the_integer_range_lives_its_whole_life(
    admin_client: AsyncClient, db_session: AsyncSession, world: SimpleNamespace, high_sequences: None
) -> None:
    from specivo.tasks.embeddings import _embed_sources_async

    admin = admin_client.state.user
    resp = await admin_client.post(
        "/api/v1/projects/BIGK/issues/", json={"project_key": "BIGK", "tracker_id": world.tracker.id, "subject": "Dune"}
    )
    assert resp.status_code == 201, resp.text
    key, issue_id = resp.json()["key"], resp.json()["id"]

    # Created over REST with a file, with an id past INTEGER (the file's container id too).
    resp = await admin_client.post(
        f"/api/v1/issues/{key}/journals/with-files/",
        data={"notes": "Sandpipers counted along the northern dune ridge."},
        files=[("files", ("count.txt", b"sandpipers: 42", "text/plain"))],
    )
    assert resp.status_code == 201, resp.text
    journal_id = resp.json()["id"]
    assert journal_id > _INT4_MAX

    # A field change writes a detail row past INTEGER too.
    lock_version = (await admin_client.get(f"/api/v1/issues/{key}/")).json()["lock_version"]
    resp = await admin_client.patch(
        f"/api/v1/issues/{key}/", json={"subject": "Dune survey", "lock_version": lock_version}
    )
    assert resp.status_code == 200, resp.text
    detail_ids = (
        await db_session.scalars(select(JournalDetail.id).join(Journal).where(Journal.issue_id == issue_id))
    ).all()
    assert detail_ids
    assert min(detail_ids) > _INT4_MAX

    # Read over REST, and the live-state endpoint takes it as a baseline.
    resp = await admin_client.get(f"/api/v1/issues/{key}/journals/{journal_id}/")
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == journal_id
    assert [a["filename"] for a in resp.json()["attachments"]] == ["count.txt"]
    resp = await admin_client.get(
        f"/api/v1/issues/{key}/live-state/", params={"since": journal_id, "fields_since": journal_id}
    )
    assert resp.status_code == 200, resp.text

    # Listed by the MCP tool.
    listed = await _list_comments(db_session, admin, key)
    assert f"[#{journal_id}]" in listed

    # Reacted to.
    resp = await admin_client.post(
        f"/api/v1/issues/{key}/journals/{journal_id}/reactions/", json={"emoji": "thumbs_up"}
    )
    assert resp.status_code in (200, 201), resp.text

    # Indexed: its chunk ids are past INTEGER, it is found by keyword, and embedded.
    chunk_ids = (
        await db_session.scalars(
            select(SearchChunk.id)
            .join(SearchSource, SearchSource.id == SearchChunk.source_id)
            .where(SearchSource.source_type == "journal", SearchSource.entity_id == journal_id)
        )
    ).all()
    assert chunk_ids
    assert min(chunk_ids) > _INT4_MAX
    results, _total, _counts = await SearchService().search(db_session, "sandpipers", admin, scope="comments")
    assert journal_id in {r.id for r in results}
    await _embed_sources_async([("journal", journal_id)])
    embedded = await db_session.scalar(
        select(func.count()).select_from(ChunkEmbedding).where(ChunkEmbedding.chunk_id.in_(chunk_ids))
    )
    assert embedded == len(chunk_ids)

    # Deleted, with its chunks, embeddings and reactions.
    journal = await db_session.get(Journal, journal_id)
    await db_session.delete(journal)
    await db_session.commit()
    assert await db_session.get(Journal, journal_id) is None
    assert (
        await db_session.scalar(select(func.count()).select_from(SearchChunk).where(SearchChunk.id.in_(chunk_ids))) == 0
    )
    assert (
        await db_session.scalar(
            select(func.count()).select_from(ChunkEmbedding).where(ChunkEmbedding.chunk_id.in_(chunk_ids))
        )
        == 0
    )
    assert (
        await db_session.scalar(select(func.count()).select_from(Reaction).where(Reaction.journal_id == journal_id))
        == 0
    )
