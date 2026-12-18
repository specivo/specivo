"""Only ``specivo.search.vectors`` (the package) touches the vector tables (wiki "Database Design", "Vectors").

Two guards, each also run on a deliberate violation so a broken guard cannot
pass quietly:

- the import-linter contract "Only the vector module uses the vector tables"
  (``pyproject.toml``) protects their models, :mod:`specivo.models.vectors`;
- a scan of the application's source for SQL naming ``chunk_embeddings`` or
  ``entity_vectors`` (``FROM``, ``JOIN``, ``INTO``, ``UPDATE``, ``TABLE``), which
  the contract cannot see in raw SQL strings. Prose that names a table is fine.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.import_contract_helpers import ROOT, lint

pytestmark = pytest.mark.unit

_CONTRACT = "Only the vector module uses the vector tables"
#: The modules allowed to hold SQL on the vector tables: the store itself and the table definitions.
_ALLOWED = {
    Path("specivo/search/vectors/__init__.py"),
    Path("specivo/search/vectors/documents.py"),
    Path("specivo/models/vectors.py"),
}
_VECTOR_SQL = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:public\.)?(?:chunk_embeddings|entity_vectors)\b", re.IGNORECASE
)


def vector_sql(path: Path) -> list[str]:
    """``"file:line: text"`` for each line of *path* with SQL naming a vector table."""
    found: list[str] = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if _VECTOR_SQL.search(line):
            found.append(f"{path}:{number}: {line.strip()}")
    return found


def test_no_module_but_the_vector_module_has_sql_on_the_vector_tables() -> None:
    found: list[str] = []
    for path in sorted((ROOT / "specivo").rglob("*.py")):
        if path.relative_to(ROOT) not in _ALLOWED:
            found.extend(vector_sql(path))
    assert found == []


def test_the_vector_module_is_where_the_sql_is() -> None:
    assert vector_sql(ROOT / "specivo/search/vectors/__init__.py")
    assert vector_sql(ROOT / "specivo/search/vectors/documents.py")


def test_the_scan_finds_sql_on_a_vector_table(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch.py"
    scratch.write_text(
        'SQL = "SELECT 1 FROM chunk_embeddings ce WHERE ce.model_id = 1"\n'
        "OTHER = 'join  public.entity_vectors ev ON true'\n"
        '"""Prose: the rows of chunk_embeddings are dropped with the model."""\n'
    )
    assert [line.split(": ", 1)[0].rsplit(":", 1)[1] for line in vector_sql(scratch)] == ["1", "2"]


def test_the_vector_module_may_use_the_vector_models(tmp_path: Path) -> None:
    result = lint(
        tmp_path,
        [_CONTRACT],
        {
            "specivo.models.vectors": "",
            "specivo.search.vectors": "from specivo.models.vectors import ChunkEmbedding\n",
            "specivo.models": "import specivo.models.vectors\n",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_service_importing_the_vector_models_breaks_the_build(tmp_path: Path) -> None:
    result = lint(
        tmp_path,
        [_CONTRACT],
        {
            "specivo.models.vectors": "",
            "specivo.services.search_service": "from specivo.models.vectors import ChunkEmbedding\n",
        },
    )
    assert result.returncode != 0
    assert f"{_CONTRACT} BROKEN" in result.stdout, result.stdout
