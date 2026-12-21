"""Full-text profiles and bounded keyword candidates for issue and wiki link suggestions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple

from sqlalchemy import Integer, bindparam, delete, select, text, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import SIMILAR_LINKS_CANDIDATE_MARGIN, SIMILAR_LINKS_MIN_ITEMS, SIMILAR_LINKS_TOP_K
from specivo.models.link_suggestion import EntityKeywordProfile, ProjectLexemeStat
from specivo.models.search import SearchSource

_PROFILE_SIZE = 25
# Score a bounded shortlist per item, target project and target type.
_CANDIDATES = 4 * (SIMILAR_LINKS_TOP_K + SIMILAR_LINKS_CANDIDATE_MARGIN)


class KeywordNeighbour(NamedTuple):
    item_type: str
    item_id: int
    other_type: str
    other_id: int
    other_project_id: int
    score: float


def weighted_jaccard(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    common = sum(min(a[word], b[word]) for word in a.keys() & b.keys())
    total = sum(a.values()) + sum(b.values()) - common
    return common / total if total else 0.0


def score(a: Mapping[str, float], b: Mapping[str, float], title_similarity: float) -> float:
    return 0.7 * weighted_jaccard(a, b) + 0.3 * title_similarity


# Only issue bodies and wiki content enter the profiles. Search indexes comments and
# attachments separately, and using them here could expose words from restricted notes.
_ENABLED_MODULE = """
    SELECT 1 FROM enabled_modules m WHERE m.project_id = s.project_id
        AND m.name = CASE s.source_type WHEN 'issue' THEN 'issue_tracking' ELSE 'wiki' END
"""
_TERMS = """
    SELECT s.id, s.project_id, words.lexeme, sum(greatest(cardinality(words.positions), 1))::int AS tf
    FROM search_sources s
    JOIN search_chunks c ON c.source_id = s.id
    CROSS JOIN LATERAL unnest(c.search_vector) AS words
    WHERE s.project_id = :project_id
      AND s.source_type IN ('issue', 'wiki_page') AND EXISTS (__enabled_module__)
      AND (:all_sources OR s.id = ANY(:sources))
    GROUP BY s.id, s.project_id, words.lexeme
""".replace("__enabled_module__", _ENABLED_MODULE)
_PUBLIC_DOCUMENT = """
    NOT EXISTS (SELECT 1 FROM issues i WHERE s.source_type = 'issue' AND i.id = s.entity_id AND i.is_private)
"""
_PROJECT_DOCUMENTS = _TERMS.replace(":project_id", "%s").replace(
    "AND (:all_sources OR s.id = ANY(:sources))", f"AND ({_PUBLIC_DOCUMENT})"
)
_STATS = text("""
    INSERT INTO project_lexeme_stats (project_id, lexeme, ndoc)
    SELECT :project_id, word, ndoc
    FROM ts_stat(format(
        'SELECT array_to_tsvector(array_agg(lexeme)) FROM (' || :terms || ') terms GROUP BY id',
        CAST(:project_id AS integer)
    ))
""")
_REFRESH = text(
    """
    WITH documents AS (
        SELECT count(*) AS total FROM search_sources s
        WHERE s.project_id = :project_id
          AND s.source_type IN ('issue', 'wiki_page') AND EXISTS (__enabled_module__)
          AND (__public_document__)
    ),
    weighted AS (
        SELECT terms.*, (1 + ln(tf)) *
            (1 + ln((greatest(documents.total, stats.ndoc) + 1.0) / (1 + coalesce(stats.ndoc, 0)))) AS weight
        FROM (__profile_terms__) terms LEFT JOIN project_lexeme_stats stats USING (project_id, lexeme)
        CROSS JOIN documents
    ),
    ranked AS (
        SELECT *, row_number() OVER (PARTITION BY id ORDER BY weight DESC, lexeme) AS rank FROM weighted
    )
    INSERT INTO entity_keyword_profiles (search_source_id, lexemes, weights, frequencies)
    SELECT id, array_agg(lexeme ORDER BY rank), array_agg(weight::real ORDER BY rank), array_agg(tf ORDER BY rank)
    FROM ranked WHERE rank <= :size GROUP BY id
    ON CONFLICT (search_source_id) DO UPDATE SET
        lexemes = excluded.lexemes, weights = excluded.weights, frequencies = excluded.frequencies, updated_at = now()
""".replace("__enabled_module__", _ENABLED_MODULE)
    .replace("__profile_terms__", _TERMS)
    .replace("__public_document__", _PUBLIC_DOCUMENT)
).bindparams(bindparam("sources", type_=ARRAY(Integer)))

_REMOVE = text("""
    DELETE FROM entity_keyword_profiles p USING search_sources s
    WHERE p.search_source_id = s.id AND s.project_id = :project_id
      AND (:all_sources OR s.id = ANY(:sources))
      AND NOT EXISTS (
          SELECT 1 FROM search_chunks c WHERE c.source_id = s.id AND length(c.search_vector) > 0
      )
""").bindparams(bindparam("sources", type_=ARRAY(Integer)))


async def refresh_profiles(session: AsyncSession, project_id: int, sources: list[int] | None = None) -> None:
    """Refresh document frequencies for a sweep and rebuild the affected source profiles."""
    if sources is None:
        await session.execute(delete(ProjectLexemeStat).where(ProjectLexemeStat.project_id == project_id))
        await session.execute(_STATS, {"project_id": project_id, "terms": _PROJECT_DOCUMENTS})
    params = {"project_id": project_id, "all_sources": sources is None, "sources": sources or [], "size": _PROFILE_SIZE}
    await session.execute(_REMOVE, params)
    await session.execute(_REFRESH, params)


async def profile_chunk(
    session: AsyncSession, project_id: int, after: tuple[str, int] | None, limit: int
) -> list[tuple[str, int, int]]:
    """Next (type, entity ID, source ID) rows in sweep order."""
    key = tuple_(SearchSource.source_type, SearchSource.entity_id)
    stmt = (
        select(SearchSource.source_type, SearchSource.entity_id, SearchSource.id)
        .join(EntityKeywordProfile, EntityKeywordProfile.search_source_id == SearchSource.id)
        .where(SearchSource.project_id == project_id)
        .order_by(SearchSource.source_type, SearchSource.entity_id)
        .limit(limit)
    )
    if after is not None:
        stmt = stmt.where(key > after)
    return [(kind, entity_id, source_id) for kind, entity_id, source_id in await session.execute(stmt)]


_NEIGHBOURS = text(
    """
    WITH eligible AS NOT MATERIALIZED (
        SELECT s.id, s.project_id, s.entity_id, s.source_type, p.lexemes, p.weights, p.frequencies
        FROM search_sources s JOIN entity_keyword_profiles p ON p.search_source_id = s.id
        WHERE s.project_id = ANY(:projects) AND s.source_type IN ('issue', 'wiki_page')
          AND EXISTS (__enabled_module__)
    ),
    qualified AS (
        SELECT project_id, count(*) FILTER (WHERE (__public_document__)) AS total
        FROM eligible s GROUP BY project_id HAVING count(*) >= :min_items
    )
    SELECT src.source_type AS item_type, src.entity_id AS item_id, nb.source_type AS other_type,
           nb.entity_id AS other_id, nb.project_id AS other_project_id,
           src.lexemes AS src_words, coalesce(weights.src_weights, src.weights) AS src_weights,
           nb.lexemes AS other_words, coalesce(weights.other_weights, nb.weights) AS other_weights,
           similarity(coalesce(si.subject, sw.title), coalesce(ni.subject, nw.title)) AS title_similarity
    FROM eligible src
    JOIN qualified home ON home.project_id = src.project_id
    CROSS JOIN qualified destination
    CROSS JOIN (VALUES ('issue'), ('wiki_page')) AS kind(value)
    CROSS JOIN LATERAL (
        SELECT other.* FROM eligible other
        WHERE other.project_id = destination.project_id AND other.source_type = kind.value
          AND other.id <> src.id AND other.lexemes && src.lexemes
        ORDER BY cardinality(ARRAY(
            SELECT unnest(src.lexemes) INTERSECT SELECT unnest(other.lexemes)
        )) DESC, other.id
        LIMIT :candidates
    ) nb
    LEFT JOIN LATERAL (
        SELECT array_agg(w ORDER BY ord) FILTER (WHERE side = 0) AS src_weights,
               array_agg(w ORDER BY ord) FILTER (WHERE side = 1) AS other_weights
        FROM (
            SELECT 0 AS side, * FROM unnest(src.lexemes, src.frequencies) WITH ORDINALITY AS t(lexeme, tf, ord)
            UNION ALL
            SELECT 1, * FROM unnest(nb.lexemes, nb.frequencies) WITH ORDINALITY AS t(lexeme, tf, ord)
        ) terms
        JOIN qualified reference ON reference.project_id = CASE
            WHEN (src.source_type, src.entity_id) < (nb.source_type, nb.entity_id) THEN src.project_id
            ELSE nb.project_id
        END
        LEFT JOIN project_lexeme_stats stats ON stats.project_id = reference.project_id AND stats.lexeme = terms.lexeme
        CROSS JOIN LATERAL (
            SELECT (1 + ln(tf)) *
                (1 + ln((greatest(reference.total, stats.ndoc) + 1.0) / (1 + coalesce(stats.ndoc, 0)))) AS w
        ) weighted
        WHERE src.project_id <> nb.project_id
    ) weights ON true
    LEFT JOIN issues si ON src.source_type = 'issue' AND si.id = src.entity_id
    LEFT JOIN wiki_pages sw ON src.source_type = 'wiki_page' AND sw.id = src.entity_id
    LEFT JOIN issues ni ON nb.source_type = 'issue' AND ni.id = nb.entity_id
    LEFT JOIN wiki_pages nw ON nb.source_type = 'wiki_page' AND nw.id = nb.entity_id
    WHERE src.project_id = :project_id AND (:all_sources OR src.id = ANY(:sources))
""".replace("__enabled_module__", _ENABLED_MODULE).replace("__public_document__", _PUBLIC_DOCUMENT)
).bindparams(bindparam("sources", type_=ARRAY(Integer)), bindparam("projects", type_=ARRAY(Integer)))


async def neighbours(
    session: AsyncSession, project_id: int, sources: list[int] | None, peers: tuple[int, ...] = ()
) -> list[KeywordNeighbour]:
    rows = await session.execute(
        _NEIGHBOURS,
        {
            "project_id": project_id,
            "projects": [project_id, *peers],
            "all_sources": sources is None,
            "sources": sources or [],
            "min_items": SIMILAR_LINKS_MIN_ITEMS,
            "candidates": _CANDIDATES,
        },
    )
    out = [
        KeywordNeighbour(
            r.item_type,
            r.item_id,
            r.other_type,
            r.other_id,
            r.other_project_id,
            score(
                dict(zip(r.src_words, r.src_weights, strict=True)),
                dict(zip(r.other_words, r.other_weights, strict=True)),
                r.title_similarity or 0.0,
            ),
        )
        for r in rows
    ]
    return sorted(out, key=lambda n: (n.item_type, n.item_id, -n.score, n.other_type, n.other_id))
