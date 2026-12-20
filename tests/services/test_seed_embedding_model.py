"""Service tests for seed_embedding_model() against a real database."""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.cli.seed import seed_embedding_model
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.search import vectors

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_NAME = "multilingual-e5-small"


@pytest.fixture(autouse=True)
async def _no_embedding_models(db_session: AsyncSession) -> None:
    """Start from an empty table; the rollback at teardown restores whatever a migration seeded."""
    await db_session.execute(delete(EmbeddingModel))
    await db_session.flush()


async def _all(db: AsyncSession) -> list[EmbeddingModel]:
    return list((await db.execute(select(EmbeddingModel))).scalars().all())


async def test_creates_the_default_local_model(db_session: AsyncSession) -> None:
    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    assert model.name == _NAME
    assert model.model_name == _NAME
    assert model.provider == "local"
    assert model.dimensions == 384
    assert model.is_default is True


async def test_creates_the_models_vector_storage(db_session: AsyncSession) -> None:
    """A fresh install has no model when the migrations run: the seed's model gets its partitions here."""
    await seed_embedding_model(db_session)
    (model,) = await _all(db_session)

    partitions = await db_session.execute(
        text("SELECT to_regclass(:c)::text, to_regclass(:i)::text"),
        {"c": vectors.CHUNKS.partition(model.id), "i": vectors.CHUNKS.index(model.id)},
    )
    assert partitions.one() == (f"chunk_embeddings_m{model.id}", f"ix_chunk_embeddings_m{model.id}_hnsw")
    source = SearchSource(source_type="issue", entity_id=1, project_id=await _any_project(db_session))
    db_session.add(source)
    await db_session.flush()
    chunk = SearchChunk(source_id=source.id, chunk_index=0, content="Seeded")
    db_session.add(chunk)
    await db_session.flush()
    vector = [0.0] * 384
    vector[5] = 1.0
    await vectors.upsert(db_session, model.id, chunk.id, vector)
    assert await vectors.nearest(db_session, model, vector, 1) == [(chunk.id, pytest.approx(1.0, abs=1e-3))]


async def _any_project(db: AsyncSession) -> int:
    from tests.factories.project import ProjectFactory

    project = ProjectFactory.build(key="SEEDVEC", identifier="seed-vec")
    db.add(project)
    await db.flush()
    return project.id


async def test_is_idempotent(db_session: AsyncSession) -> None:
    await seed_embedding_model(db_session)
    await seed_embedding_model(db_session)

    assert len(await _all(db_session)) == 1


async def test_does_not_overwrite_admin_changes(db_session: AsyncSession) -> None:
    db_session.add(
        EmbeddingModel(name=_NAME, provider="ollama", model_name=_NAME, dimensions=512, is_default=True),
    )
    await db_session.flush()

    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    assert (model.provider, model.dimensions) == ("ollama", 512)


async def test_the_bundled_model_is_not_registered_when_another_model_replaced_it(db_session: AsyncSession) -> None:
    """An administrator replaced and dropped the bundled model: the next start must not bring it back."""
    db_session.add(EmbeddingModel(name="other", provider="ollama", model_name="other", dimensions=768, is_default=True))
    await db_session.flush()

    await seed_embedding_model(db_session)

    assert [m.name for m in await _all(db_session)] == ["other"]


async def test_a_fresh_install_registers_it_active(db_session: AsyncSession) -> None:
    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    assert (model.state, model.activated_at is not None, model.retired_at) == ("active", True, None)


async def test_a_retired_bundled_model_is_left_alone(db_session: AsyncSession) -> None:
    """Replaced, in its grace period: neither made the default again nor given storage."""
    db_session.add(
        EmbeddingModel(
            name=_NAME, provider="local", model_name=_NAME, dimensions=384, is_default=False, state="retired"
        )
    )
    await db_session.flush()

    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    assert (model.is_default, model.state) == (False, "retired")
    found = await db_session.scalar(text("SELECT to_regclass(:c)::text"), {"c": vectors.CHUNKS.partition(model.id)})
    assert found is None


async def test_a_bundled_model_being_built_gets_partitions_without_indexes(db_session: AsyncSession) -> None:
    """Its backfill loads the partition first and builds the index after (several times faster)."""
    db_session.add(
        EmbeddingModel(
            name=_NAME, provider="local", model_name=_NAME, dimensions=384, is_default=False, state="building"
        )
    )
    await db_session.flush()

    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    partitions = await db_session.execute(
        text("SELECT to_regclass(:c)::text, to_regclass(:i)::text"),
        {"c": vectors.CHUNKS.partition(model.id), "i": vectors.CHUNKS.index(model.id)},
    )
    assert partitions.one() == (f"chunk_embeddings_m{model.id}", None)


async def test_existing_model_becomes_default_when_none_is(db_session: AsyncSession) -> None:
    db_session.add(EmbeddingModel(name=_NAME, provider="local", model_name=_NAME, dimensions=384, is_default=False))
    await db_session.flush()

    await seed_embedding_model(db_session)

    (model,) = await _all(db_session)
    assert model.is_default is True


async def test_existing_non_default_model_left_alone_when_another_is_default(db_session: AsyncSession) -> None:
    db_session.add(EmbeddingModel(name="other", provider="ollama", model_name="other", dimensions=768, is_default=True))
    db_session.add(EmbeddingModel(name=_NAME, provider="local", model_name=_NAME, dimensions=384, is_default=False))
    await db_session.flush()

    await seed_embedding_model(db_session)

    by_name = {m.name: m for m in await _all(db_session)}
    assert by_name[_NAME].is_default is False
