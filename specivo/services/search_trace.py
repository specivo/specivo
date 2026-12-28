"""Which embedding model a search used, and an override for offline replay.

Two context variables, both read by ``SearchService.semantic_search``:

- :func:`tracing` collects the model that served the semantic side of the
  searches run inside it (a hybrid search runs one), so the impression can
  name it without asking the database again;
- :func:`using_model` makes the searches inside it rank with another model
  than the default one: the replay of logged queries against a candidate
  (``specivo.services.search_eval``). Nothing on a request path sets it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from specivo.models.search import EmbeddingModel


@dataclass(slots=True)
class SearchTrace:
    """The embedding model the traced search ranked with (its id and fingerprint, or none: keyword only).

    ``failed``: the search failed or timed out and its caller showed no results instead; such a
    search is no impression (it would read as a query nothing matched).
    """

    model_id: int | None = None
    model_fingerprint: str | None = None
    min_similarity: float | None = None
    failed: bool = False
    #: The query a model was asked to embed, that model and what it answered (None: it could not).
    embedded: tuple[str, EmbeddingModel, str | None] | None = None


_trace: ContextVar[SearchTrace | None] = ContextVar("search_trace", default=None)
_override: ContextVar[EmbeddingModel | None] = ContextVar("search_model_override", default=None)


@contextmanager
def tracing() -> Iterator[SearchTrace]:
    """Collect the model the searches inside the block used."""
    trace = SearchTrace()
    token = _trace.set(trace)
    try:
        yield trace
    finally:
        _trace.reset(token)


def note_model(model: EmbeddingModel, min_similarity: float | None) -> None:
    """Record *model* on the trace of the running search, if one is traced."""
    trace = _trace.get()
    if trace is not None:
        trace.model_id = model.id
        trace.model_fingerprint = model.fingerprint
        trace.min_similarity = min_similarity


def note_query_vector(query: str, model: EmbeddingModel, vector: str | None) -> None:
    """Record what *model* made of *query*, so another part of the same search does not ask again."""
    trace = _trace.get()
    if trace is not None:
        trace.embedded = (query, model, vector)


def query_vector(query: str) -> tuple[EmbeddingModel, str | None] | None:
    """What :func:`note_query_vector` recorded for *query* in the running search; None when nothing did."""
    trace = _trace.get()
    if trace is None or trace.embedded is None or trace.embedded[0] != query:
        return None
    return trace.embedded[1:]


def note_failure() -> None:
    """Mark the running search, if one is traced, as failed: it showed no results because of an error."""
    trace = _trace.get()
    if trace is not None:
        trace.failed = True


@contextmanager
def using_model(model: EmbeddingModel | None) -> Iterator[None]:
    """Rank the semantic side of the searches inside the block with *model* (None: the default model)."""
    token = _override.set(model)
    try:
        yield
    finally:
        _override.reset(token)


def model_override() -> EmbeddingModel | None:
    """The model :func:`using_model` asks for, or None."""
    return _override.get()
