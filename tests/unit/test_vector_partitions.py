"""Statements of the vector store, per model size: partition and index names, the index, the nearest query."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from specivo.core.vector_partitions import (
    MAX_INDEXED_DIMENSIONS,
    ModelVectorTable,
    VectorStorageError,
    check_dimensions,
    hnsw_index_sql,
    vector_cast,
)
from specivo.search import vectors

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("dims", [3, 384, 768, 1536, MAX_INDEXED_DIMENSIONS])
def test_the_index_and_the_nearest_query_use_the_same_cast(dims: int) -> None:
    model = SimpleNamespace(id=7, dimensions=dims)
    index = vectors.CHUNKS.index_sql(model.id, dims)
    assert index == (
        "CREATE INDEX IF NOT EXISTS ix_chunk_embeddings_m7_hnsw ON chunk_embeddings_m7 "
        f"USING hnsw ((embedding::halfvec({dims})) halfvec_cosine_ops)"
    )
    sql = vectors.nearest_sql(model)  # type: ignore[arg-type]
    distance = f"ce.embedding::halfvec({dims}) <=> CAST(:query_vector AS halfvec({dims}))"
    assert f"ORDER BY {distance}" in sql
    assert f"(1 - ({distance})) AS score" in sql
    assert "WHERE ce.model_id = 7" in sql
    assert "LIMIT :candidates" in sql


def test_the_exact_scores_need_no_size() -> None:
    sql = vectors.scored_sql(SimpleNamespace(id=12, dimensions=384))  # type: ignore[arg-type]
    assert "(1 - (ce.embedding <=> CAST(:query_vector AS halfvec))) AS score" in sql
    assert "WHERE ce.model_id = 12" in sql


def test_the_project_limit_is_applied_inside_the_index_scan_or_through_the_project_index() -> None:
    model = SimpleNamespace(id=7, dimensions=384)
    unfiltered = vectors.nearest_sql(model)  # type: ignore[arg-type]
    assert "vector_projects" not in unfiltered
    filtered = vectors.nearest_sql(model, by_project=True)  # type: ignore[arg-type]
    assert "WHERE ce.model_id = 7 AND (ce.project_id + 0) = ANY(:vector_projects)" in filtered
    assert "ORDER BY ce.embedding::halfvec(384) <=>" in filtered
    exact = vectors.scored_sql(model, by_project=True)  # type: ignore[arg-type]
    assert "WHERE ce.model_id = 7 AND ce.project_id = ANY(:vector_projects)" in exact
    assert "vector_projects" not in vectors.scored_sql(model)  # type: ignore[arg-type]


def test_names_per_model_and_schema() -> None:
    assert vectors.CHUNKS.partition(5) == "chunk_embeddings_m5"
    assert vectors.ENTITIES.partition(5) == "entity_vectors_m5"
    assert vectors.ENTITIES.index(5) == "ix_entity_vectors_m5_hnsw"
    conv = ModelVectorTable("conv.passage_embeddings", "embedding")
    assert conv.partition(2) == "conv.passage_embeddings_m2"
    assert conv.index(2) == "ix_passage_embeddings_m2_hnsw"
    assert conv.qualified_index(2) == "conv.ix_passage_embeddings_m2_hnsw"


def test_a_partial_index_per_model_for_a_shared_table() -> None:
    sql = hnsw_index_sql("ix_passages_m3_hnsw", "conv.passages_2026_12", "embedding", 768, model_id=3)
    assert sql.endswith("USING hnsw ((embedding::halfvec(768)) halfvec_cosine_ops) WHERE model_id = 3")


@pytest.mark.parametrize("dims", [0, -1, MAX_INDEXED_DIMENSIONS + 1, 16000, True, "384"])
def test_a_size_pgvector_cannot_index_is_refused(dims: object) -> None:
    with pytest.raises(VectorStorageError):
        check_dimensions(dims)  # type: ignore[arg-type]
    with pytest.raises(VectorStorageError):
        vectors.nearest_sql(SimpleNamespace(id=1, dimensions=dims))  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["chunk_embeddings; DROP TABLE x", "Chunk", "a.b.c", "x y"])
def test_names_that_are_not_plain_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not plain"):
        vector_cast(name, 3)
    with pytest.raises(ValueError, match="not plain"):
        ModelVectorTable(name, "embedding").partition(1)
