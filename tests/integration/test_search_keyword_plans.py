"""Keyword search reads the full-text GIN indexes, never every row.

The tsquery is a constant of the statement (one per search language), so a
rare word is found through ``ix_issues_search_gin``,
``ix_wiki_contents_search_gin_current`` and ``ix_search_chunks_fts`` rather
than by scanning ``issues``, ``wiki_contents`` and ``search_chunks``. The
claim is about plans, so the test seeds a few thousand rows in its
transaction, ``ANALYZE`` s the tables and reads the plan of the statement the
search ran (with its parameters): on an empty table the planner picks a
sequential scan whatever the indexes are.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.services.search_service import SearchService
from tests.integration.decision_world import World, build_world

# ANALYZE holds a lock on the hot tables until the test's rollback: not alongside other workers.
pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_ROWS = 5000
_RARE = "quokkaword"


@contextmanager
def _keyword_statements(db: AsyncSession) -> Iterator[list[tuple[str, Any]]]:
    """The keyword-search statements (with their parameters) run inside the block."""
    seen: list[tuple[str, Any]] = []
    engine = db.bind.sync_engine  # type: ignore[union-attr]

    def _record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        if "_hits AS MATERIALIZED" in statement:
            seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def _nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    found = [plan]
    for child in plan.get("Plans", []):
        found.extend(_nodes(child))
    return found


async def _seed(db: AsyncSession, w: World, project: Project) -> None:
    """Issues, wiki versions and comments in *project*, every one holding the word ``common``.

    The rare word is in one issue, one page's current version and one comment.
    """
    open_issue = w.issues["open"]
    columns = (
        await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = 'issues' AND is_generated = 'NEVER'"
                " AND column_name NOT IN ('id', 'sequence_number', 'subject', 'description', 'search_vector',"
                " 'project_id', 'project_key')"
                " ORDER BY ordinal_position"
            )
        )
    ).scalars()
    names = ", ".join(columns)
    await db.execute(
        text(
            f"INSERT INTO issues ({names}, project_id, project_key, sequence_number, subject, description)"
            f" SELECT {names}, :project, :key, 1000 + g, 'Ticket ' || md5(g::text), 'Common words for ticket ' || g"
            " FROM issues, generate_series(1, :rows) g WHERE id = :id"
        ),
        {"rows": _ROWS, "id": open_issue.id, "project": project.id, "key": project.key},
    )
    await db.execute(
        text(f"UPDATE issues SET subject = 'Ticket {_RARE}' WHERE project_id = :p AND sequence_number = 1500"),
        {"p": project.id},
    )
    issue_id = await db.scalar(
        text("SELECT id FROM issues WHERE project_id = :p AND sequence_number = 1001"), {"p": project.id}
    )
    wiki_id = await db.scalar(text("SELECT id FROM wikis WHERE project_id = :p"), {"p": project.id})
    if wiki_id is None:
        wiki_id = await db.scalar(text("INSERT INTO wikis (project_id) VALUES (:p) RETURNING id"), {"p": project.id})
    # Wiki pages with three versions each; the rare word only in one page's current version.
    await db.execute(
        text(
            "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT :wiki, 'Page ' || g, 'page-' || g"
            " FROM generate_series(1, :pages) g"
        ),
        {"pages": _ROWS // 3, "wiki": wiki_id},
    )
    await db.execute(
        text(
            "INSERT INTO wiki_contents (page_id, author_id, text, version)"
            " SELECT wp.id, :author,"
            " CASE WHEN v = 3 AND wp.slug = 'page-7' THEN :rare ELSE 'Common text ' || md5(wp.id || '-' || v) END, v"
            " FROM wiki_pages wp, generate_series(1, 3) v WHERE wp.wiki_id = :wiki AND wp.slug LIKE 'page-%'"
        ),
        {"author": w.user("manager").id, "rare": f"Notes {_RARE}", "wiki": wiki_id},
    )
    # Comments with their chunks; the rare word in one.
    await db.execute(
        text(
            "INSERT INTO journals (issue_id, project_id, user_id, notes, sequence)"
            " SELECT :issue, :project, :user,"
            " CASE WHEN g = 77 THEN :rare ELSE 'Common comment ' || md5(g::text) END, 100 + g"
            " FROM generate_series(1, :rows) g"
        ),
        {
            "issue": issue_id,
            "project": project.id,
            "user": w.user("manager").id,
            "rare": f"Seen a {_RARE} today",
            "rows": _ROWS,
        },
    )
    await db.execute(
        text(
            "INSERT INTO search_sources (source_type, entity_id, project_id)"
            " SELECT 'journal', j.id, j.project_id FROM journals j"
            " WHERE j.issue_id = :issue AND j.sequence > 100"
        ),
        {"issue": issue_id},
    )
    await db.execute(
        text(
            "INSERT INTO search_chunks (source_id, chunk_index, content)"
            " SELECT ss.id, 0, j.notes FROM search_sources ss JOIN journals j ON j.id = ss.entity_id"
            " WHERE ss.source_type = 'journal' AND j.issue_id = :issue AND j.sequence > 100"
        ),
        {"issue": issue_id},
    )
    # The rows just written sit in the GIN indexes' pending lists, which make the planner shun them;
    # autovacuum moves them into the index on a live instance.
    for index in ("ix_issues_search_gin", "ix_wiki_contents_search_gin_current", "ix_search_chunks_fts"):
        await db.execute(text("SELECT gin_clean_pending_list(CAST(:index AS regclass))"), {"index": index})
    for table in ("issues", "wikis", "wiki_pages", "wiki_contents", "journals", "search_sources", "search_chunks"):
        await db.execute(text(f"ANALYZE {table}"))


async def _plan_nodes(
    db: AsyncSession, w: World, who: str, query: str, scope: str, **kwargs: Any
) -> tuple[list[Any], list[dict[str, Any]]]:
    with _keyword_statements(db) as statements:
        results, _total, _counts = await SearchService().search(db, query, user=w.user(who), scope=scope, **kwargs)
    [(statement, parameters)] = statements
    connection = await db.connection()
    plan = (await connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {statement}", parameters)).scalar_one()
    return results, _nodes(plan[0]["Plan"])


def _shape(nodes: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    return [(n["Node Type"], n.get("Index Name") or n.get("Relation Name")) for n in nodes]


def _seq_scanned(nodes: list[dict[str, Any]]) -> set[str | None]:
    return {node.get("Relation Name") for node in nodes if node["Node Type"] == "Seq Scan"}


@pytest.mark.parametrize(
    ("scope", "index", "table"),
    [
        ("issues", "ix_issues_search_gin", "issues"),
        ("wiki", "ix_wiki_contents_search_gin_current", "wiki_contents"),
        ("comments", "ix_search_chunks_fts", "search_chunks"),
    ],
)
async def test_a_rare_word_is_found_through_the_gin_index(
    db_session: AsyncSession, scope: str, index: str, table: str
) -> None:
    w = await build_world(db_session, "SKP")
    await _seed(db_session, w, w.project)
    for who, kwargs in (("admin", {}), ("manager", {}), ("manager", {"project_id": w.project.id})):
        results, nodes = await _plan_nodes(db_session, w, who, _RARE, scope, **kwargs)
        assert len(results) == 1, (who, scope, results)
        used = {node.get("Index Name") for node in nodes if node["Node Type"] == "Bitmap Index Scan"}
        assert index in used, (who, kwargs, _shape(nodes))
        assert table not in _seq_scanned(nodes), (who, kwargs, _shape(nodes))


async def test_a_reader_of_a_small_project_never_scans_the_big_ones(db_session: AsyncSession) -> None:
    """A common word, searched by someone who reads one small project, starts from that project's rows.

    The rows sit in a project the reader cannot see (``<P>H``); without the
    readable-project list, the plan walked every match newest first and
    tested visibility row by row.
    """
    w = await build_world(db_session, "SKR")
    await _seed(db_session, w, w.hidden)
    for scope in ("issues", "wiki", "comments", "all"):
        results, nodes = await _plan_nodes(db_session, w, "reader", "common", scope)
        assert all(r.project_key != w.hidden.key for r in results), scope
        scanned = _seq_scanned(nodes) & {"issues", "wiki_contents", "search_chunks"}
        assert not scanned, (scope, _shape(nodes))
