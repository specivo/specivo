"""The one change the bench makes to the application: a fixed query vector instead of a model.

Semantic and hybrid search embed the query with the default model; the bench
replaces that step with a fixed 384-d vector (the dataset's vectors are
synthetic too), so no model loads and every run sends the same vector. The
in-process runner and the uvicorn workers of the concurrency run (through
:mod:`bench.app`) both apply it.
"""

from __future__ import annotations

from typing import Any

#: A fixed query vector (384-d).
QUERY_VECTOR = "[" + ",".join(f"{((i * 7919) % 1000) / 1000 - 0.5:.3f}" for i in range(384)) + "]"
_TARGET = "_query_vector_literal"


def patch_query_vector() -> None:
    """Replace ``search_service._query_vector_literal``; fail loudly when the application no longer has it."""
    from specivo.services import search_service

    if not callable(getattr(search_service, _TARGET, None)):
        raise SystemExit(
            f"specivo.services.search_service.{_TARGET} is gone: update bench/patches.py to the new embedding step"
        )

    async def fixed(_service: Any, _query: str, _model: Any, _session: Any = None) -> str:
        return QUERY_VECTOR

    setattr(search_service, _TARGET, fixed)
