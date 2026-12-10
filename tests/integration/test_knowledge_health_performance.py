"""Each knowledge health rule is one statement, and a report over 2,000 issues and 300 pages stays in its bounds.

The data is factory-built in bulk: issues of three trackers in every status, finished ones with the
history entry that finished them, pages with typed links to issues, mentions and broken links,
decisions. There is no AI provider and no embedding model: nothing here needs one.
"""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.wiki import WikiContent, WikiPage
from specivo.services import knowledge_health
from specivo.services.knowledge_health import RuleContext, all_rules, run_rule, settings_of
from specivo.services.knowledge_health_access import reader_access
from specivo.services.knowledge_health_report import report
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.knowledge_health_world import NOW, World, build_world

# Serial: the tests time each statement against the product's timeout, which only
# means something on a machine that other test workers are not loading.
pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.slow, pytest.mark.serial]

ISSUES = 2000
PAGES = 300
_ANALYZED = ("issues", "journals", "journal_details", "entity_links", "wiki_pages", "wiki_contents", "decisions")


async def _bulk(db: AsyncSession, world: World) -> None:
    project, author = world.project, world.user("manager")
    trackers = [world.trackers[name].id for name in ("feature", "bug", "task")]
    statuses = [world.statuses[name] for name in ("new", "resolved", "closed")]
    rows = [
        {
            "project_id": project.id,
            "project_key": project.key,
            "sequence_number": n,
            "tracker_id": trackers[n % 3],
            "status_id": statuses[(n // 3) % 3].id,
            "priority_id": world.priority_id,
            "author_id": author.id,
            "subject": f"Issue {n}",
            "is_private": n % 17 == 0,
            "created_at": NOW - timedelta(days=200 - n % 150),
            "lock_version": 1,
        }
        for n in range(1, ISSUES + 1)
    ]
    issue_ids = list((await db.scalars(insert(Issue).returning(Issue.id, sort_by_parameter_order=True), rows)).all())
    project.issue_sequence = ISSUES
    finished = [(n, issue_id) for n, issue_id in enumerate(issue_ids, start=1) if (n // 3) % 3]
    journal_rows = [
        {
            "issue_id": issue_id,
            "project_id": project.id,
            "user_id": author.id,
            "sequence": 1,
            "created_at": NOW - timedelta(days=(n % 120) + 1),
        }
        for n, issue_id in finished
    ]
    journal_ids = list(
        (await db.scalars(insert(Journal).returning(Journal.id, sort_by_parameter_order=True), journal_rows)).all()
    )
    details = [
        {
            "journal_id": journal_id,
            "property": "attr",
            "prop_key": "status_id",
            "old_value": str(statuses[0].id),
            "new_value": str(statuses[(n // 3) % 3].id),
        }
        for journal_id, (n, _issue_id) in zip(journal_ids, finished, strict=True)
    ]
    await db.execute(insert(JournalDetail), details)

    wiki = world.wikis[project.id]
    page_rows = [
        {"wiki_id": wiki.id, "title": f"Page {n}", "slug": f"page-{n}", "created_at": NOW - timedelta(days=60)}
        for n in range(1, PAGES + 1)
    ]
    page_ids = list((await db.scalars(insert(WikiPage).returning(WikiPage.id), page_rows)).all())
    await db.execute(
        insert(WikiContent),
        [
            {
                "page_id": pid,
                "author_id": author.id,
                "text": "Notes.",
                "version": v,
                "created_at": NOW - timedelta(days=90 - v * 20),
            }
            for pid in page_ids
            for v in (1, 2, 3)
        ],
    )
    links = []
    for n, pid in enumerate(page_ids):
        issue_id = issue_ids[(n * 7) % ISSUES]
        links.append(_typed(project.id, pid, issue_id, "documents" if n % 2 else "implements"))
        links.append(_mention(project.id, pid, issue_ids[(n * 11) % ISSUES], f"{project.key}-{(n * 11) % ISSUES + 1}"))
        links.append(_mention(project.id, pid, None, f"{project.key}-{ISSUES + n + 1}"))
    await db.execute(insert(EntityLink), links)
    await db.execute(
        insert(Decision),
        [
            {
                "project_id": project.id,
                "number": n,
                "title": f"Decision {n}",
                "statement": "x",
                "status": "accepted",
                "author_id": author.id,
                "created_at": NOW - timedelta(days=n),
                "lock_version": 1,
            }
            for n in range(1, 101)
        ],
    )
    await db.flush()


def _typed(project_id: int, page_id: int, issue_id: int, link_type: str) -> dict:
    return {
        "source_type": "wiki_page",
        "source_wiki_page_id": page_id,
        "source_project_id": project_id,
        "kind": "typed_link",
        "link_type": link_type,
        "target_type": "issue",
        "target_issue_id": issue_id,
        "target_project_id": project_id,
        "target_ref": str(issue_id),
        "origin": "person",
    }


def _mention(project_id: int, page_id: int, issue_id: int | None, ref: str) -> dict:
    return {
        "source_type": "wiki_page",
        "source_wiki_page_id": page_id,
        "source_project_id": project_id,
        "kind": "mention",
        "target_type": "issue",
        "target_issue_id": issue_id,
        "target_project_id": project_id,
        "target_ref": ref,
        "origin": "text",
    }


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "KHP")
    await _bulk(db_session, w)
    await db_session.commit()
    # A real database has statistics for its tables. Here the rows sit in the test's
    # transaction, which autovacuum never sees, and late in a CI run the shared tables'
    # statistics describe other tests' leftovers, so the planner could pick a plan
    # no installation would get. ANALYZE counts the rows this transaction wrote.
    for table in _ANALYZED:
        await db_session.execute(text(f"ANALYZE {table}"))
    return w


async def test_each_rule_is_one_statement_within_the_timeout(db_session: AsyncSession, world: World) -> None:
    access = await reader_access(db_session, world.user("viewer"), world.project)
    ctx = RuleContext(db_session, access, settings_of(world.project), NOW)
    for rule in all_rules():
        with recorded_statements(db_session) as statements:
            started = time.perf_counter()
            found = await run_rule(rule, ctx)
            elapsed_ms = (time.perf_counter() - started) * 1000
        queries = [s for s in statements if not s.lstrip().upper().startswith("SET LOCAL")]
        assert len(queries) == 1, (rule.name, queries)
        assert found is not None, f"{rule.name} timed out"
        assert elapsed_ms < knowledge_health.STATEMENT_TIMEOUT_MS, (rule.name, elapsed_ms)


async def test_a_full_report_finds_and_bounds(db_session: AsyncSession, world: World) -> None:
    for who in ("viewer", "manager", "admin"):
        started = time.perf_counter()
        result = await report(db_session, world.user(who), world.project, limit=50, now=NOW)
        elapsed_ms = (time.perf_counter() - started) * 1000
        assert result.timed_out == [], who
        assert result.totals["stale_page"] > 0 and result.totals["resolved_without_docs"] > 0
        assert result.totals["broken_link"] == PAGES
        assert result.totals["decision_without_issue"] == 100 - 13
        assert elapsed_ms < 5 * knowledge_health.STATEMENT_TIMEOUT_MS, (who, elapsed_ms)
    viewer = await report(db_session, world.user("viewer"), world.project, now=NOW)
    manager = await report(db_session, world.user("manager"), world.project, now=NOW)
    # Private issues: the viewer sees fewer findings about issues than the manager.
    assert viewer.totals["resolved_without_docs"] < manager.totals["resolved_without_docs"]
