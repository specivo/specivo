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


async def _seed(db: AsyncSession, w: World) -> None:
    open_issue = w.issues["open"]
    columns = (
        await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = 'issues' AND is_generated = 'NEVER'"
                " AND column_name NOT IN ('id', 'sequence_number', 'subject', 'description', 'search_vector')"
                " ORDER BY ordinal_position"
            )
        )
    ).scalars()
    names = ", ".join(columns)
    await db.execute(
        text(
            f"INSERT INTO issues ({names}, sequence_number, subject, description)"
            f" SELECT {names}, 1000 + g, 'Ticket ' || md5(g::text), 'Common words for ticket ' || g"
            " FROM issues, generate_series(1, :rows) g WHERE id = :id"
        ),
        {"rows": _ROWS, "id": open_issue.id},
    )
    await db.execute(
        text(f"UPDATE issues SET subject = 'Ticket {_RARE}' WHERE project_id = :p AND sequence_number = 1500"),
        {"p": w.project.id},
    )
    # Wiki pages with three versions each; the rare word only in one page's current version.
    await db.execute(
        text(
            "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT wp.wiki_id, 'Page ' || g, 'page-' || g"
            " FROM wiki_pages wp, generate_series(1, :pages) g WHERE wp.id = :page"
        ),
        {"pages": _ROWS // 3, "page": w.page.id},  # type: ignore[union-attr]
    )
    await db.execute(
        text(
            "INSERT INTO wiki_contents (page_id, author_id, text, version)"
            " SELECT wp.id, :author,"
            " CASE WHEN v = 3 AND wp.slug = 'page-7' THEN :rare ELSE 'Text ' || md5(wp.id || '-' || v) END, v"
            " FROM wiki_pages wp, generate_series(1, 3) v WHERE wp.slug LIKE 'page-%'"
        ),
        {"author": w.user("manager").id, "rare": f"Notes {_RARE}"},
    )
    # Comments with their chunks; the rare word in one.
    await db.execute(
        text(
            "INSERT INTO journals (issue_id, project_id, user_id, notes, sequence)"
            " SELECT :issue, :project, :user,"
            " CASE WHEN g = 77 THEN :rare ELSE 'Comment ' || md5(g::text) END, 100 + g"
            " FROM generate_series(1, :rows) g"
        ),
        {
            "issue": open_issue.id,
            "project": w.project.id,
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
        {"issue": open_issue.id},
    )
    await db.execute(
        text(
            "INSERT INTO search_chunks (source_id, chunk_index, content)"
            " SELECT ss.id, 0, j.notes FROM search_sources ss JOIN journals j ON j.id = ss.entity_id"
            " WHERE ss.source_type = 'journal' AND j.issue_id = :issue AND j.sequence > 100"
        ),
        {"issue": open_issue.id},
    )
    # The rows just written sit in the GIN indexes' pending lists, which make the planner shun them;
    # autovacuum moves them into the index on a live instance.
    for index in ("ix_issues_search_gin", "ix_wiki_contents_search_gin_current", "ix_search_chunks_fts"):
        await db.execute(text("SELECT gin_clean_pending_list(CAST(:index AS regclass))"), {"index": index})
    for table in ("issues", "wiki_pages", "wiki_contents", "journals", "search_sources", "search_chunks"):
        await db.execute(text(f"ANALYZE {table}"))


async def _plan_nodes(db: AsyncSession, w: World, who: str, scope: str, **kwargs: Any) -> list[dict[str, Any]]:
    with _keyword_statements(db) as statements:
        results, _total, _counts = await SearchService().search(db, _RARE, user=w.user(who), scope=scope, **kwargs)
    assert len(results) == 1, (who, scope, results)
    [(statement, parameters)] = statements
    connection = await db.connection()
    plan = (await connection.exec_driver_sql(f"EXPLAIN (FORMAT JSON) {statement}", parameters)).scalar_one()
    return _nodes(plan[0]["Plan"])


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
    await _seed(db_session, w)
    for who, kwargs in (("admin", {}), ("manager", {}), ("manager", {"project_id": w.project.id})):
        nodes = await _plan_nodes(db_session, w, who, scope, **kwargs)
        used = {node.get("Index Name") for node in nodes if node["Node Type"] == "Bitmap Index Scan"}
        shape = [(n["Node Type"], n.get("Index Name") or n.get("Relation Name")) for n in nodes]
        assert index in used, (who, kwargs, shape)
        scanned = {node.get("Relation Name") for node in nodes if node["Node Type"] == "Seq Scan"}
        assert table not in scanned, (who, kwargs, scanned)
