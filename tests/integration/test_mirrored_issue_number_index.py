"""Search reads a mirrored issue by its forge number through ``ix_mirrored_issues_external_number``.

Search pins ``#8`` and ``GitHub #8`` by joining ``mirrored_issues.external_number``
to the number. The partial index (``issue_id IS NOT NULL``, the rows search can
match) lets that join probe the index instead of reading the table. The plan
is taken of the statement search really runs, with sequential scans priced out
(on a test table this small the planner may rightly prefer one; the test asks
whether the join *can* use the index), and the index must be probed by the
number, not read whole.
"""

from __future__ import annotations

import pytest

from specivo.services.search_service import SearchService
from tests.fixtures.forge_hooks import issues_payload
from tests.integration import issue_mirror_support as support
from tests.integration.issue_mirror_support import block, connect, deliver, mirrored_issues
from tests.sql_plans import plan_of, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

# The support module's fixtures, re-exported for pytest.
mirror = support.mirror
queued = support.queued

INDEX = "ix_mirrored_issues_external_number"


@pytest.mark.parametrize("query", ["#8", "GitHub #8"])
async def test_search_by_forge_number_reads_the_number_index(client, db_session, mirror, queued, query) -> None:
    integration = await connect(client, db_session, mirror, mirror_block=block(mirror, notify_user_ids=[]))
    await deliver(client, db_session, mirror, integration, issues_payload(number=8), queued)
    (issue,) = await mirrored_issues(db_session, mirror.project)

    with recorded(db_session, "JOIN mirrored_issues mi") as statements:
        found, _total, _ = await SearchService().search(db_session, query, user=mirror.alice)
    assert issue.display_key in [r.title for r in found]
    assert len(statements) == 1, "search should run exactly one statement joining mirrored_issues"

    statement, parameters = statements[0]
    nodes = await plan_of(db_session, statement, parameters, seqscan_off=True)
    reads = [node for node in nodes if node.get("Index Name") == INDEX]
    assert reads, f"the plan reads no {INDEX}"
    assert all("external_number" in node.get("Index Cond", "") for node in reads)
