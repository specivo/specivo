"""Search reads a mirrored issue by its forge number through ``ix_mirrored_issues_external_number``.

Search pins ``#8`` and ``GitHub #8`` by joining ``mirrored_issues.external_number``
to the number. The partial index (``issue_id IS NOT NULL``, the rows search can
match) lets that join probe the index instead of reading the table.

The plan is taken of the statement search really runs, with sequential scans,
hash and merge joins and materialized inner sides priced out, so the join is a
nested loop. Which side it reads once per row, and whether that read probes
the index by the number or reads it whole, follows the statistics: when the
table looks empty (autovacuum analyzed it while it held only other tests'
uncommitted rows), a whole read costs the same as a lookup and the planner may
pick either. So the test seeds a few hundred linked mirrored issues and
analyzes the table in its own transaction first. ``ANALYZE`` there counts the
transaction's own rows, and its lock keeps autovacuum from analyzing the table
again before the plan is taken. The row count it writes stays after the
rollback, for every connection, so the test is ``serial``; it runs under a
statement timeout.
"""

from __future__ import annotations

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.issue_mirror import MirroredIssue
from specivo.services.search_service import SearchService
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, mirrored_issues
from tests.sql_plans import describe, plan_of, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

# The support module's fixtures, re-exported for pytest.
mirror = support.mirror
queued = support.queued

INDEX = "ix_mirrored_issues_external_number"
SEEDED = 300


async def _seed_linked(db: AsyncSession, like: Issue, count: int) -> None:
    """*count* more issues mirrored from the same repository as *like* (numbers 1000 up), each linked."""
    await db.execute(text("SET LOCAL statement_timeout = '60s'"))
    mirrored = (await db.execute(select(MirroredIssue).where(MirroredIssue.issue_id == like.id))).scalar_one()
    issues = [
        {
            "project_id": like.project_id,
            "project_key": like.project_key,
            "sequence_number": 1000 + n,
            "tracker_id": like.tracker_id,
            "status_id": like.status_id,
            "priority_id": like.priority_id,
            "author_id": like.author_id,
            "subject": f"Seeded mirror {n}",
        }
        for n in range(count)
    ]
    ids = list((await db.execute(insert(Issue).returning(Issue.id), issues)).scalars())
    rows = [
        {
            "project_id": mirrored.project_id,
            "integration_id": mirrored.integration_id,
            "issue_id": issue_id,
            "provider": mirrored.provider,
            "host": mirrored.host,
            "external_id": f"seeded-{n}",
            "external_number": 1000 + n,
            "repo_full_name": mirrored.repo_full_name,
        }
        for n, issue_id in enumerate(ids)
    ]
    await db.execute(insert(MirroredIssue), rows)
    # Counts this transaction's own rows; other connections' uncommitted rows are not seen.
    await db.execute(text("ANALYZE mirrored_issues"))


@pytest.mark.parametrize("query", ["#8", "GitHub #8"])
async def test_search_by_forge_number_reads_the_number_index(client, db_session, mirror, queued, query) -> None:
    integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
    await deliver(client, db_session, mirror, integration, issues_payload(number=8), queued)
    (issue,) = await mirrored_issues(db_session, mirror.project)
    await _seed_linked(db_session, issue, SEEDED)

    with recorded(db_session, "JOIN mirrored_issues mi") as statements:
        found, _total, _ = await SearchService().search(db_session, query, user=mirror.alice)
    assert issue.display_key in [r.title for r in found]
    assert len(statements) == 1, "search should run exactly one statement joining mirrored_issues"

    statement, parameters = statements[0]
    nodes = await plan_of(db_session, statement, parameters, seqscan_off=True, joins_off=True)
    reads = [node for node in nodes if node.get("Index Name") == INDEX]
    assert reads, f"the plan reads no {INDEX}:\n{describe(nodes)}"
    assert all("external_number" in node.get("Index Cond", "") for node in reads), describe(nodes)
