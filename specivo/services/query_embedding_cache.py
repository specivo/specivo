"""A short-lived Redis cache of search query embeddings.

Embedding a query runs the model (in the embeddings worker, see
:mod:`specivo.services.query_embedding_relay`). People repeat queries,
page through results (each page is a new request) and search for the same
popular terms, so the vector is kept in Redis for
``SEARCH_QUERY_EMBEDDING_CACHE_SECONDS`` (default 300; 0 turns it off).

The key holds everything that decides the vector: the model row, its name,
its size, the query prefix it uses, and the query text with runs of
whitespace collapsed and the ends trimmed. Case is kept, since some models
are cased. The text embedded is that same normalised text, so a cache hit and
a miss give the same vector.

Vectors are stored as base64 float32, the precision pgvector stores them at.
A missing, unreadable or unavailable cache means the query is embedded as if
there were no cache; a failure here never fails a search.
"""

from __future__ import annotations

import hashlib
import logging
import re

from specivo.core.config import get_settings
from specivo.core.constants import MAX_QUERY_CHARS
from specivo.core.error_text import describe_error
from specivo.core.redis import REDIS_ERRORS, get_redis
from specivo.models.search import EmbeddingModel
from specivo.services import query_embedding_relay
from specivo.services.embedding_service import EmbeddingService
from specivo.services.query_embedding_relay import pack_vector, unpack_vector

logger = logging.getLogger(__name__)

_KEY_PREFIX = "qemb:v1"
_WHITESPACE = re.compile(r"\s+")


def normalise_query(text: str) -> str:
    """*text* with runs of whitespace collapsed to one space and the ends trimmed."""
    return _WHITESPACE.sub(" ", text).strip()


def cache_key(text: str, model: EmbeddingModel) -> str:
    """The Redis key for the embedding of *text* by *model*."""
    material = "\x00".join(
        (
            model.model_name,
            str(model.dimensions),
            "" if model.query_prefix is None else f"={model.query_prefix}",
            normalise_query(text),
        )
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{_KEY_PREFIX}:{model.id}:{digest}"


async def embed_query(
    service: EmbeddingService,
    text: str,
    model: EmbeddingModel,
    *,
    before_wait: query_embedding_relay.BeforeWait | None = None,
) -> list[float] | None:
    """The query embedding of *text*, from the cache when it holds one.

    On a miss the vector comes from the embeddings worker or from this
    process (``SEARCH_QUERY_EMBEDDER``, see
    :mod:`specivo.services.query_embedding_relay`). Returns None when the
    model cannot run or the worker did not answer in time; that answer is
    not cached.
    Only the first ``MAX_QUERY_CHARS`` characters count, so the key matches
    the text that is embedded. *before_wait* runs just before the worker is
    asked (see :func:`~specivo.services.query_embedding_relay.embed_query_text`).
    Exceptions from the model propagate, so the caller's handling of a broken
    model is unchanged.
    """
    query = normalise_query(text[:MAX_QUERY_CHARS])
    ttl = get_settings().search_query_embedding_cache_seconds
    if ttl <= 0:
        return await query_embedding_relay.embed_query_text(service, query, model, before_wait=before_wait)

    key = cache_key(query, model)
    redis = None
    try:
        redis = await get_redis()
        cached = await redis.get(key)
    except REDIS_ERRORS as exc:  # the cache is optional
        logger.debug("Query embedding cache unavailable (%s)", describe_error(exc))
        cached = None
    if cached:
        vector = unpack_vector(cached, model.dimensions)
        if vector is not None:
            return vector

    vector = await query_embedding_relay.embed_query_text(service, query, model, before_wait=before_wait)
    if vector is not None and redis is not None:
        try:
            await redis.set(key, pack_vector(vector), ex=ttl)
        except REDIS_ERRORS as exc:  # the cache is optional
            logger.debug("Could not store a query embedding (%s)", describe_error(exc))
    return vector
