"""Decisions in search: the SQL of the ``decision`` result type, and the status each hit shows.

A decision is indexed as one ``search_sources`` row of source type
``decision`` whose chunk is its title, statement and rationale
(``search_index_service``); its status is never indexed but read when the
search runs (:func:`fill_statuses`), so superseding a decision needs no
reindex and a superseded decision is still found, with its status.

Who sees a hit is the decision log's read rule (``decision_access``): view
issues (issue tracking on) **or** read the wiki (wiki on) in the decision's
project. :func:`visible_sql` is that rule over the search's
``user_visibility`` CTE and module gates, so a hidden decision is left out of
the ranked rows, of the per-type counts and of the total alike, inside the
query and before any ``LIMIT``. The project filter of the search (and an API
key's project limit, already folded into it) applies as for every other type.

A hit's ``title`` is the decision's ref (``decision:ACME/12``), ``subtitle``
its title, ``snippet`` the highlighted passage of its text.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.decision import Decision
from specivo.schemas.search import SearchResult, SearchResultType, SearchSourceType
from specivo.services import search_person_binding
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.permission_service import Permission
from specivo.services.search_module_gate import WIKI_GATE, ModuleGate

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: Decisions are read with issue tracking on (and ``view_issues``) or the wiki on (and ``view_wiki``).
ISSUE_GATE = ModuleGate.for_permission(Permission.VIEW_ISSUES)

_SRT = SearchResultType.DECISION.value
_SST = SearchSourceType.DECISION.value
#: The scope and per-type count key of decisions.
SCOPE = "decisions"


#: The semantic query's CASE arms and joins for a decision chunk (``ss`` is its source): ref, title, project.
SEMANTIC_TITLE = f"WHEN ss.source_type = '{_SST}' THEN 'decision:' || dec_p.key || '/' || CAST(dec.number AS text)"
SEMANTIC_SUBTITLE = f"WHEN ss.source_type = '{_SST}' THEN dec.title"
SEMANTIC_PROJECT_KEY = f"WHEN ss.source_type = '{_SST}' THEN dec_p.key"
SEMANTIC_JOINS = f"""LEFT JOIN decisions dec ON ss.source_type = '{_SST}' AND dec.id = ss.entity_id
                LEFT JOIN projects dec_p ON dec_p.id = dec.project_id"""


def visible_sql(user: User, project_id_column: str) -> str:
    """A predicate, without a leading AND, admitting the decisions of the project in *project_id_column*.

    Needs the ``user_visibility`` CTE (none for administrators) and the
    parameters of both module gates; for an agent working for a person, each
    arm asks the person's ``person_visibility`` too (``search_person_binding``).
    """
    issues = ISSUE_GATE.sql(project_id_column)
    wiki = WIKI_GATE.sql(project_id_column)
    if acts_as_admin(user):
        return f"({issues} OR {wiki})"
    person_issues = search_person_binding.project_sql(user, project_id_column, "pv.visibility_level > 0")
    person_wiki = search_person_binding.wiki_sql(user, project_id_column)
    return f"""((EXISTS (SELECT 1 FROM user_visibility uv
                     WHERE uv.project_id = {project_id_column} AND uv.visibility_level > 0) AND {issues}{person_issues})
             OR (EXISTS (SELECT 1 FROM user_visibility uv
                     WHERE uv.project_id = {project_id_column} AND uv.can_view_wiki) AND {wiki}{person_wiki}))"""  # noqa: S608


def fts_candidates(user: User, tsquery: str, project_filter: str) -> str:
    """Keyword candidates among decisions (``search_keyword``): the newest matches, at most ``:rank_candidates``.

    *tsquery* is the branch's constant tsquery; *project_filter* the branch's
    and the search's project clauses (on ``sc.project_id`` / ``d.project_id``).
    """
    return f"""
        SELECT d.id, sc.id AS doc_id, d.project_id AS pid, sc.search_vector AS sv, {tsquery} AS query
        FROM search_chunks sc
        JOIN search_sources ss ON ss.id = sc.source_id AND ss.source_type = '{_SST}'
        JOIN decisions d ON d.id = ss.entity_id
        WHERE sc.source_type = '{_SST}' AND sc.search_vector @@ {tsquery}
        {project_filter}
        AND {visible_sql(user, "d.project_id")}
        ORDER BY sc.id DESC LIMIT :rank_candidates
    """  # noqa: S608


def fts_page(hits: str) -> str:
    """The best ``:part_limit`` decision hits of the CTE *hits* as keyword result rows (``search_keyword``)."""
    return f"""
        SELECT '{_SRT}' AS result_type, d.id, 'decision:' || dp.key || '/' || CAST(d.number AS text) AS title,
               d.title AS subtitle, sc.content AS doc, h.doc_id, h.cfg, h.query, h.score, dp.key AS project_key
        FROM (SELECT * FROM {hits} ORDER BY score DESC, id DESC, doc_id DESC LIMIT :part_limit) h
        JOIN search_chunks sc ON sc.id = h.doc_id
        JOIN decisions d ON d.id = h.id
        JOIN projects dp ON dp.id = d.project_id
    """  # noqa: S608


def semantic_branch(user: User) -> str:
    """The semantic query's alternative for decision chunks (``ss`` is the chunk's source)."""
    return f"""(ss.source_type = '{_SST}' AND EXISTS (
                        SELECT 1 FROM decisions d2 WHERE d2.id = ss.entity_id
                        AND {visible_sql(user, "d2.project_id")}
                    ))"""  # noqa: S608


async def fill_statuses(session: AsyncSession, results: Sequence[SearchResult]) -> None:
    """Give each decision hit its status as it is now (one query, none without a decision hit)."""
    ids = {r.id for r in results if r.result_type == _SRT}
    if not ids:
        return
    statuses = dict((await session.execute(select(Decision.id, Decision.status).where(Decision.id.in_(ids)))).all())
    for result in results:
        if result.result_type == _SRT:
            result.status = statuses.get(result.id)
