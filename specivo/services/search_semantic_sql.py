"""The SQL of semantic search around its candidate chunks: the ranked page, and the prefilter of the exact rounds.

:func:`ranked_sql` is the second phase of ``SearchService.semantic_search``:
it joins the ``nearest`` candidates to their live owners, applies the
reader's visibility and the search's filters, and keeps the best chunk per
entity.

:class:`Prefilter` narrows the exact rounds (``search_semantic_scan``) to the
chunks of the sources the search's own filters leave: the issues of a status,
a tracker or a tag, the source types of a scope. A selective filter then gets
an exact ranking over its few chunks (the true nearest, and an exact total)
however large the instance is, instead of index rounds whose widest window
holds only a handful of its matches. The prefilter is a superset of the
matches: visibility and every other condition are still applied by
:func:`ranked_sql`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from specivo.core.constants import SEARCH_SNIPPET_MAX_CHARS
from specivo.schemas.search import SearchResultType, SearchSourceType
from specivo.search.vectors import PROJECTS_PARAM
from specivo.services import search_decisions

__all__ = ["Prefilter", "SemanticWhere", "ranked_sql"]

_SRT_WIKI = SearchResultType.WIKI.value
_SRT_COMMENT = SearchResultType.COMMENT.value

_SST_ISSUE = SearchSourceType.ISSUE.value
_SST_WIKI_PAGE = SearchSourceType.WIKI_PAGE.value
_SST_JOURNAL = SearchSourceType.JOURNAL.value
_SST_ATTACHMENT = SearchSourceType.ATTACHMENT.value

#: The source type of each kind of result a semantic search scope names.
_KIND_SOURCE = {
    "issue": _SST_ISSUE,
    "wiki": _SST_WIKI_PAGE,
    "comment": _SST_JOURNAL,
    "att": _SST_ATTACHMENT,
    "decision": SearchSourceType.DECISION.value,
}


@dataclass(frozen=True, slots=True)
class Prefilter:
    """The sources a semantic search's filters leave, as a ``SELECT`` of their chunk ids.

    *kinds* are the result kinds the scope searches (``issue``, ``wiki``,
    ``comment``, ``att``, ``decision``); *issue_filter* and *wiki_filter* are
    ``AND ...`` conditions on ``i2`` (an issue) and ``wp2`` (a wiki page), or
    empty. Their parameters are bound by the search's statement.
    """

    kinds: tuple[str, ...]
    issue_filter: str = ""
    wiki_filter: str = ""

    def sql(self, *, by_project: bool) -> str:
        """``SELECT sc.id`` of the chunks left; with *by_project*, of the projects in ``:vector_projects`` only.

        One arm per kind, so each is read through its own index: a filtered
        kind from its entities (an issue status through ``ix_issues_status_id``),
        the others through ``ix_search_chunks_type_project_id``.
        """
        project = f"AND sc.project_id = ANY(:{PROJECTS_PARAM})" if by_project else ""
        arms = []
        for kind in self.kinds:
            if kind == "issue" and self.issue_filter.strip():
                arms.append(_entity_arm("issues i2", "i2", _SST_ISSUE, self.issue_filter, project))
            elif kind == "wiki" and self.wiki_filter.strip():
                arms.append(_entity_arm("wiki_pages wp2", "wp2", _SST_WIKI_PAGE, self.wiki_filter, project))
            else:
                source_type = _KIND_SOURCE[kind]
                arms.append(f"SELECT sc.id FROM search_chunks sc WHERE sc.source_type = '{source_type}' {project}")  # noqa: S608
        return "\n                UNION ALL\n                ".join(arms)


class SemanticWhere(NamedTuple):
    """The ranked query's ``WHERE`` alternatives per source type, and the prefilter of the exact rounds (or None)."""

    branches: str
    prefilter: Prefilter | None


def _entity_arm(entities: str, alias: str, source_type: str, condition: str, project: str) -> str:
    """The chunks of the *entities* (aliased *alias*) that meet *condition*."""
    return f"""SELECT sc.id FROM {entities}
                JOIN search_sources ss ON ss.source_type = '{source_type}' AND ss.entity_id = {alias}.id
                JOIN search_chunks sc ON sc.source_id = ss.id
                WHERE true {condition} {project}"""  # noqa: S608 - fragments built by the search service


def ranked_sql(project_filter: str, score_filter: str, sem_where_or: str) -> str:
    """The query ranking the visible ``nearest`` chunks: the best chunk per entity, at most ``:needed`` rows.

    ``match_count`` on every row is the number of visible entities among the
    candidates before the ``LIMIT``: the total the rounds report
    (``search_semantic_scan``).
    """
    return f"""
            SELECT result_type, id, title, subtitle, snippet, score, project_key,
                count(*) OVER () AS match_count
            FROM (
                SELECT DISTINCT ON (ss.source_type, ss.entity_id)
                    CASE ss.source_type
                        WHEN '{_SST_WIKI_PAGE}' THEN '{_SRT_WIKI}'
                        WHEN '{_SST_JOURNAL}' THEN '{_SRT_COMMENT}'
                        ELSE ss.source_type
                    END as result_type,
                    ss.entity_id as id,
                    CASE
                        WHEN ss.source_type = '{_SST_ISSUE}' THEN
                            iss.project_key || '-' || iss.sequence_number
                        WHEN ss.source_type = '{_SST_WIKI_PAGE}' THEN
                            wp.title
                        WHEN ss.source_type = '{_SST_JOURNAL}' THEN
                            cmt_iss.project_key || '-' || cmt_iss.sequence_number
                        WHEN ss.source_type = '{_SST_ATTACHMENT}' THEN
                            CASE
                                WHEN att.container_type = 'Issue' THEN
                                    att_iss.project_key || '-' || CAST(att_iss.sequence_number AS text)
                                WHEN att.container_type = 'WikiPage' THEN att_wp.title
                                ELSE CAST(att.container_id AS text)
                            END
                        {search_decisions.SEMANTIC_TITLE}
                        ELSE CAST(ss.entity_id AS text)
                    END as title,
                    CASE
                        WHEN ss.source_type = '{_SST_ISSUE}' THEN
                            iss.subject
                        WHEN ss.source_type = '{_SST_WIKI_PAGE}' THEN
                            wp.slug
                        WHEN ss.source_type = '{_SST_JOURNAL}' THEN
                            left(sc.content, {SEARCH_SNIPPET_MAX_CHARS})
                        WHEN ss.source_type = '{_SST_ATTACHMENT}' THEN
                            att.filename
                        {search_decisions.SEMANTIC_SUBTITLE}
                        ELSE NULL
                    END as subtitle,
                    left(sc.content, {SEARCH_SNIPPET_MAX_CHARS}) as snippet,
                    n.score,
                    CASE
                        WHEN ss.source_type = '{_SST_ISSUE}' THEN
                            iss.project_key
                        WHEN ss.source_type = '{_SST_WIKI_PAGE}' THEN
                            wp_proj.key
                        WHEN ss.source_type = '{_SST_JOURNAL}' THEN
                            cmt_iss.project_key
                        WHEN ss.source_type = '{_SST_ATTACHMENT}' THEN
                            COALESCE(att_iss_p.key, att_wp_p.key)
                        {search_decisions.SEMANTIC_PROJECT_KEY}
                        ELSE ''
                    END as project_key
                FROM nearest n
                JOIN search_chunks sc ON sc.id = n.chunk_id
                JOIN search_sources ss ON ss.id = sc.source_id
                LEFT JOIN issues iss ON ss.source_type = '{_SST_ISSUE}' AND iss.id = ss.entity_id
                LEFT JOIN wiki_pages wp ON ss.source_type = '{_SST_WIKI_PAGE}' AND wp.id = ss.entity_id
                LEFT JOIN wikis wp_w ON wp_w.id = wp.wiki_id
                LEFT JOIN projects wp_proj ON wp_proj.id = wp_w.project_id
                LEFT JOIN journals cmt_j ON ss.source_type = '{_SST_JOURNAL}' AND cmt_j.id = ss.entity_id
                LEFT JOIN issues cmt_iss ON cmt_iss.id = cmt_j.issue_id
                LEFT JOIN attachments att ON ss.source_type = '{_SST_ATTACHMENT}' AND att.id = ss.entity_id
                LEFT JOIN issues att_iss ON att.container_type = 'Issue' AND att_iss.id = att.container_id
                LEFT JOIN projects att_iss_p ON att_iss_p.id = att_iss.project_id
                LEFT JOIN wiki_pages att_wp ON att.container_type = 'WikiPage' AND att_wp.id = att.container_id
                LEFT JOIN wikis att_w ON att_w.id = att_wp.wiki_id
                LEFT JOIN projects att_wp_p ON att_wp_p.id = att_w.project_id
                {search_decisions.SEMANTIC_JOINS}
                WHERE 1=1
                {project_filter}
                {score_filter}
                AND {sem_where_or}
                ORDER BY ss.source_type, ss.entity_id, n.score DESC
            ) deduped
            ORDER BY score DESC, result_type, id
            LIMIT :needed
        """  # noqa: S608
