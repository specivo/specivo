"""The read paths of the dropped indexes still use an index, and parent deletes do not scan their children.

Migration 0114 dropped indexes whose columns lead a longer index, and indexed
foreign keys that had none. Both claims are about plans, so the tests seed
thousands of rows in the test's transaction, ``ANALYZE`` the tables and read
the plans: on an empty table the planner picks a sequential scan whatever the
indexes are.

- The hot read paths (``EXPLAIN``): the journals of an issue, the issues of a
  project, the chunks of a source, and the audit log by user and by event type
  in a date range, and a short stretch of the log. Each must use an index of
  the table, never a sequential scan.
- Parent deletes: deleting a credential, a status, a role or a time entry
  activity runs the foreign key's lookup on the child table.
  ``pg_stat_xact_user_tables`` counts the scans of the test's own transaction,
  so the test asserts the delete added an index scan and no sequential scan.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

# ANALYZE holds a lock on the hot tables until the test's rollback and writes the
# row estimates in place (the rollback keeps them): not alongside other workers.
pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_SEQ_SCAN = "Seq Scan"
_INDEX_NODES = frozenset({"Index Scan", "Index Only Scan", "Bitmap Index Scan"})


async def _analyze(db: AsyncSession, *tables: str) -> None:
    for table in tables:
        await db.execute(text(f"ANALYZE {table}"))
        # ANALYZE of a partitioned table samples its partitions but leaves their own statistics
        # empty, and the planner reads those (a skip scan needs the n_distinct of the skipped column).
        parts = await db.scalars(
            text(
                "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE i.inhparent = CAST(:t AS regclass)"
            ),
            {"t": table},
        )
        for part in list(parts):
            await db.execute(text(f"ANALYZE {part}"))


def _nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    found = [plan]
    for child in plan.get("Plans", []):
        found.extend(_nodes(child))
    return found


async def _plan(db: AsyncSession, sql: str) -> list[dict[str, Any]]:
    result = await db.execute(text(f"EXPLAIN (FORMAT JSON) {sql}"))
    return _nodes(result.scalar_one()[0]["Plan"])


async def _parent_index(db: AsyncSession, name: str) -> str:
    """The index a partition's index is attached to, or the index itself."""
    parent = await db.scalar(
        text(
            "SELECT p.relname FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent "
            "JOIN pg_class c ON c.oid = i.inhrelid WHERE c.relname = :name"
        ),
        {"name": name},
    )
    return parent or name


async def _indexes_used(db: AsyncSession, sql: str, table: str) -> set[str]:
    """The indexes the plan reads *table* (or its partitions) through; fails on a sequential scan of it."""
    used: set[str] = set()
    for node in await _plan(db, sql):
        relation = node.get("Relation Name") or ""
        on_table = relation == table or relation.startswith(f"{table}_")
        assert not (node["Node Type"] == _SEQ_SCAN and on_table), f"sequential scan of {relation}: {sql}"
        if node["Node Type"] in _INDEX_NODES and "Index Name" in node:
            used.add(await _parent_index(db, node["Index Name"]))
    return used


@pytest_asyncio.fixture
async def issue_world(db_session: AsyncSession) -> SimpleNamespace:
    """Forty projects of 100 issues with eight journals each."""
    status = StatusFactory.build(name="IQP New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="IQP Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="IQP Normal", position=2)
    user = UserFactory.build(login="iqp_user", status="active")
    projects = [ProjectFactory.build(key=f"IQPX{n}", name=f"IQP {n}") for n in range(40)]
    db_session.add_all([tracker, priority, user, *projects])
    await db_session.flush()
    ids = {"tracker": tracker.id, "status": status.id, "priority": priority.id, "user": user.id}
    await db_session.execute(
        text(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
            " author_id, subject, lock_version) "
            "SELECT p.id, p.key, g, :tracker, :status, :priority, :user, 'IQP issue ' || g, 0 "
            "FROM projects p, generate_series(1, 100) g WHERE p.key LIKE 'IQPX%'"
        ),
        ids,
    )
    await db_session.execute(
        text(
            "INSERT INTO journals (issue_id, project_id, user_id, sequence, notes, created_at) "
            "SELECT i.id, i.project_id, :user, g, 'IQP note ' || g, now() - make_interval(mins => g) "
            "FROM issues i, generate_series(1, 8) g WHERE i.project_key LIKE 'IQPX%'"
        ),
        ids,
    )
    await _analyze(db_session, "issues", "journals")
    issue_id = await db_session.scalar(text("SELECT max(id) FROM issues WHERE project_key = 'IQPX7'"))
    return SimpleNamespace(project=projects[7], issue_id=issue_id)


async def test_the_journals_and_issues_of_a_project_use_the_covering_indexes(db_session, issue_world) -> None:
    await db_session.execute(text("SET LOCAL statement_timeout = '60s'"))
    world = issue_world
    sql = f"SELECT * FROM journals WHERE issue_id = {world.issue_id} ORDER BY sequence"
    assert "uq_journals_issue_sequence" in await _indexes_used(db_session, sql, "journals")
    sql = f"SELECT * FROM journals WHERE project_id = {world.project.id} ORDER BY created_at DESC LIMIT 50"
    assert "idx_journals_project_created" in await _indexes_used(db_session, sql, "journals")
    # Both indexes lead with project_id. The ID index also covers the unordered projection.
    sql = f"SELECT id FROM issues WHERE project_id = {world.project.id}"
    used = await _indexes_used(db_session, sql, "issues")
    assert used & {"ix_issues_project_id_id", "ix_issues_project_created"}, used

    sql = f"SELECT id FROM issues WHERE project_id = {world.project.id} ORDER BY created_at DESC LIMIT 20"
    assert "ix_issues_project_created" in await _indexes_used(db_session, sql, "issues")
    sql = f"SELECT id FROM issues WHERE project_key = '{world.project.key}' AND sequence_number = 42"
    assert "uq_issue_display_key" in await _indexes_used(db_session, sql, "issues")


async def test_the_chunks_of_a_source_use_the_unique_keys(db_session) -> None:
    project = ProjectFactory.build(key="IQPCH", name="IQP chunks")
    db_session.add(project)
    await db_session.flush()
    await db_session.execute(
        text(
            "INSERT INTO search_sources (source_type, entity_id, project_id) "
            "SELECT 'iqp', g, :project FROM generate_series(1, 20000) g"
        ),
        {"project": project.id},
    )
    await db_session.execute(
        text(
            "INSERT INTO search_chunks (source_id, chunk_index, content) "
            "SELECT s.id, g, 'IQP chunk' FROM search_sources s, generate_series(0, 2) g WHERE s.source_type = 'iqp'"
        )
    )
    await _analyze(db_session, "search_sources", "search_chunks")
    source_id = await db_session.scalar(text("SELECT max(id) FROM search_sources WHERE source_type = 'iqp'"))

    sql = f"SELECT * FROM search_chunks WHERE source_id = {source_id} ORDER BY chunk_index"
    assert "uq_search_chunk" in await _indexes_used(db_session, sql, "search_chunks")
    sql = "SELECT id FROM search_sources WHERE source_type = 'iqp' AND entity_id = 12345"
    assert "uq_search_source" in await _indexes_used(db_session, sql, "search_sources")


@pytest_asyncio.fixture
async def audit_world(db_session: AsyncSession) -> SimpleNamespace:
    """60,000 audit rows of the last ten days, in time order as the log writes them.

    About 200 event types, 300 users, and an agent session on a third of the
    rows (a few hundred sessions), as on a busy instance: a test on a column
    with a single value would let any index on it win.
    """
    user = UserFactory.build(login="iqp_auditor", status="active")
    db_session.add(user)
    await db_session.flush()
    await db_session.execute(
        text(
            "INSERT INTO security_audit_logs (event_type, user_id, agent_session_id, created_at, details) "
            "SELECT 'iqp_event_' || (g % 200), :user + (g % 300), CASE WHEN g % 3 = 0 THEN g % 400 END, "
            "now() - make_interval(secs => (60000 - g) * 14), '{}' FROM generate_series(1, 60000) g"
        ),
        {"user": user.id},
    )
    await _analyze(db_session, "security_audit_logs")
    return SimpleNamespace(user_id=user.id)


async def test_the_audit_log_reads_use_their_indexes(db_session, audit_world) -> None:
    window = "created_at >= now() - interval '2 days' AND created_at < now()"
    sql = (
        f"SELECT * FROM security_audit_logs WHERE user_id = {audit_world.user_id + 7} AND {window} "
        "ORDER BY created_at DESC, id DESC LIMIT 50"
    )
    assert "ix_security_audit_user_id_created" in await _indexes_used(db_session, sql, "security_audit_logs")
    sql = (
        f"SELECT * FROM security_audit_logs WHERE event_type = 'iqp_event_7' AND {window} "
        "ORDER BY created_at DESC, id DESC LIMIT 50"
    )
    assert "ix_security_audit_event_type_created" in await _indexes_used(db_session, sql, "security_audit_logs")

    # The throttle sweep's read: a few minutes of the log, filtered on details only. With no BRIN
    # (dropped once PostgreSQL 18 became the minimum) a B-tree serves it: the time B-tree
    # (created_at DESC, id DESC) or a skip scan of a composite ending in created_at.
    sql = (
        "SELECT details ->> 'throttle_claim' FROM security_audit_logs "
        "WHERE created_at BETWEEN now() - interval '10 minutes' AND now() "
        "AND details ->> 'throttle_claim' IN ('a', 'b')"
    )
    used = await _indexes_used(db_session, sql, "security_audit_logs")
    on_created_at = {
        "ix_security_audit_created_at_id",
        "ix_security_audit_event_type_created",
        "ix_security_audit_user_id_created",
        "ix_security_audit_agent_session_created",
    }
    assert used, sql
    assert used <= on_created_at, used
    assert await _access_methods(db_session, used) == {"btree"}
    assert await db_session.scalar(text("SELECT to_regclass('idx_security_audit_created_at_brin')")) is None


async def _access_methods(db: AsyncSession, indexes: set[str]) -> set[str]:
    rows = await db.scalars(
        text(
            "SELECT DISTINCT a.amname FROM pg_class c JOIN pg_am a ON a.oid = c.relam"
            " WHERE c.relname = ANY(CAST(:names AS text[]))"
        ),
        {"names": sorted(indexes)},
    )
    return set(rows)


# ---------------------------------------------------------------------------
# Parent deletes
# ---------------------------------------------------------------------------


async def _scans(db: AsyncSession, table: str) -> tuple[int, int]:
    row = (
        await db.execute(
            text("SELECT seq_scan, coalesce(idx_scan, 0) FROM pg_stat_xact_user_tables WHERE relid = :t ::regclass"),
            {"t": table},
        )
    ).one()
    return int(row[0]), int(row[1])


async def _assert_delete_uses_indexes(db: AsyncSession, delete_sql: str, params: dict, children: list[str]) -> None:
    before = {table: await _scans(db, table) for table in children}
    await db.execute(text(delete_sql), params)
    for table in children:
        seq, idx = await _scans(db, table)
        assert seq == before[table][0], f"{delete_sql} scanned {table} sequentially"
        assert idx > before[table][1], f"{delete_sql} did not look {table} up through an index"


@pytest_asyncio.fixture
async def lookups(db_session: AsyncSession) -> SimpleNamespace:
    """Statuses, roles and trackers with full workflows, credentials with audit rows, and time entries."""
    user = UserFactory.build(login="iqp_owner", status="active")
    project = ProjectFactory.build(key="IQPDEL", name="IQP deletes")
    db_session.add_all([user, project])
    await db_session.flush()
    await db_session.execute(
        text("INSERT INTO issue_statuses (name) SELECT 'IQP S' || g FROM generate_series(1, 12) g")
    )
    await db_session.execute(text("INSERT INTO roles (name) SELECT 'IQP R' || g FROM generate_series(1, 25) g"))
    await db_session.execute(text("INSERT INTO trackers (name) SELECT 'IQP T' || g FROM generate_series(1, 4) g"))
    await db_session.execute(
        text(
            "INSERT INTO workflow_transitions (tracker_id, role_id, old_status_id, new_status_id) "
            "SELECT t.id, r.id, a.id, b.id FROM trackers t, roles r, issue_statuses a, issue_statuses b "
            "WHERE t.name LIKE 'IQP T%' AND r.name LIKE 'IQP R%' AND a.name LIKE 'IQP S%' AND b.name LIKE 'IQP S%' "
            "AND a.id <> b.id"
        )
    )
    await db_session.execute(
        text(
            "INSERT INTO workflow_field_rules (tracker_id, role_id, status_id, field_name, rule) "
            "SELECT t.id, r.id, s.id, 'field_' || g, 'required' "
            "FROM trackers t, roles r, issue_statuses s, generate_series(1, 6) g "
            "WHERE t.name LIKE 'IQP T%' AND r.name LIKE 'IQP R%' AND s.name LIKE 'IQP S%'"
        )
    )
    await db_session.execute(
        text("INSERT INTO external_systems (system_type, name, config) VALUES ('github', 'IQP system', '{}')")
    )
    system_id = await db_session.scalar(text("SELECT max(id) FROM external_systems WHERE name = 'IQP system'"))
    await db_session.execute(
        text(
            "INSERT INTO issued_credentials (system_id, agent_user_id, scope, token_hash, expires_at) "
            "SELECT :system, :user, '{}', md5('iqp' || g), now() + interval '1 day' FROM generate_series(1, 200) g"
        ),
        {"system": system_id, "user": user.id},
    )
    await db_session.execute(
        text(
            "INSERT INTO credential_audit_logs"
            " (credential_id, system_id, system_name, agent_user_id, agent_login, action, details) "
            "SELECT c.id, c.system_id, 'IQP system', c.agent_user_id, 'iqp-agent', 'used', '{}' "
            "FROM issued_credentials c, generate_series(1, 40) g WHERE c.system_id = :system"
        ),
        {"system": system_id},
    )
    await db_session.execute(
        text("INSERT INTO time_entry_activities (name, position) SELECT 'IQP A' || g, g FROM generate_series(1, 30) g")
    )
    await db_session.execute(
        text(
            "INSERT INTO time_entries (project_id, user_id, activity_id, hours, spent_on) "
            "SELECT :project, :user, a.id, 1, current_date FROM time_entry_activities a, generate_series(1, 200) g "
            "WHERE a.name LIKE 'IQP A%' AND a.name <> 'IQP A1'"
        ),
        {"project": project.id, "user": user.id},
    )
    await _analyze(db_session, "workflow_transitions", "workflow_field_rules", "credential_audit_logs", "time_entries")
    return SimpleNamespace(system_id=system_id)


async def test_deleting_a_credential_looks_up_its_audit_rows_through_an_index(db_session, lookups) -> None:
    credential = await db_session.scalar(
        text("SELECT max(id) FROM issued_credentials WHERE system_id = :s"), {"s": lookups.system_id}
    )
    await _assert_delete_uses_indexes(
        db_session, "DELETE FROM issued_credentials WHERE id = :id", {"id": credential}, ["credential_audit_logs"]
    )


async def test_deleting_a_status_looks_up_its_workflow_rows_through_an_index(db_session, lookups) -> None:
    status = await db_session.scalar(text("SELECT id FROM issue_statuses WHERE name = 'IQP S5'"))
    await _assert_delete_uses_indexes(
        db_session,
        "DELETE FROM issue_statuses WHERE id = :id",
        {"id": status},
        ["workflow_transitions", "workflow_field_rules"],
    )


async def test_deleting_a_role_looks_up_its_workflow_rows_through_an_index(db_session, lookups) -> None:
    role = await db_session.scalar(text("SELECT id FROM roles WHERE name = 'IQP R9'"))
    await _assert_delete_uses_indexes(
        db_session, "DELETE FROM roles WHERE id = :id", {"id": role}, ["workflow_transitions", "workflow_field_rules"]
    )


async def test_deleting_an_unused_activity_checks_time_entries_through_an_index(db_session, lookups) -> None:
    activity = await db_session.scalar(text("SELECT id FROM time_entry_activities WHERE name = 'IQP A1'"))
    await _assert_delete_uses_indexes(
        db_session, "DELETE FROM time_entry_activities WHERE id = :id", {"id": activity}, ["time_entries"]
    )


# ---------------------------------------------------------------------------
# Migration 0154: reads and deletes that lost an index of their own
# ---------------------------------------------------------------------------


async def test_issues_of_a_recurring_pattern_use_the_occurrence_key(db_session, issue_world) -> None:
    # ix_issues_recurring_pattern_id went: the partial unique key leads with the column,
    # and "= x" implies its "IS NOT NULL" predicate.
    sql = "SELECT id FROM issues WHERE recurring_pattern_id = 4242"
    assert "uq_issue_occurrence" in await _indexes_used(db_session, sql, "issues")


async def test_a_projects_usage_by_day_uses_the_unattended_index(db_session) -> None:
    # ix_ai_usage_entries_project_date went: (project, unattended, day) serves a day range
    # without "unattended" through a skip scan over its two values (PostgreSQL 18+), which
    # EXPLAIN ANALYZE shows as more than one search of the index.
    # Rows and the queried range lie in one month, the monthly partition the table keeps for it (or its default), and
    # the range is selective: a skip scan only pays when it leaves out most of each project's rows.
    first = date.today().replace(day=1)
    user = UserFactory.build(login="iqp_usage", status="active")
    projects = [ProjectFactory.build(key=f"IQPU{n}", name=f"IQP usage {n}") for n in range(20)]
    db_session.add_all([user, *projects])
    await db_session.flush()
    await db_session.execute(
        text(
            "INSERT INTO ai_usage_entries (project_id, user_id, reporter_user_id, source, tool_slug, model,"
            " usage_date, priced_at, unattended) "
            "SELECT p.id, :user, :user, 'manual', 'claude-code', 'iqp-model', CAST(:first AS date) + (g % 28),"
            " now(), g % 3 = 0 FROM projects p, generate_series(1, 400) g WHERE p.key LIKE 'IQPU%'"
        ),
        {"user": user.id, "first": first},
    )
    await _analyze(db_session, "ai_usage_entries")
    sql = (
        f"SELECT id FROM ai_usage_entries WHERE project_id = {projects[3].id}"
        f" AND usage_date BETWEEN '{first}' AND '{first + timedelta(days=1)}'"
    )
    assert "ix_ai_usage_entries_project_unattended_date" in await _indexes_used(db_session, sql, "ai_usage_entries")
    result = await db_session.execute(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}"))
    plan = result.scalar_one()[0]["Plan"]
    # ai_usage_entries is partitioned by month: the plan reads the partitions' own indexes, which
    # are attached to the parent index of the same definition.
    scans = [
        node
        for node in _nodes(plan)
        if "Index Name" in node
        and await _parent_index(db_session, node["Index Name"]) == "ix_ai_usage_entries_project_unattended_date"
    ]
    assert scans and all(node["Index Searches"] > 1 for node in scans), scans


async def test_the_own_issues_of_a_member_are_read_through_a_bitmap_or(db_session, issue_world) -> None:
    # The "own" visibility reads author OR assignee OR on behalf of: every branch needs an
    # index (ix_issues_on_behalf_of_id is the partial one), or the list scans the table.
    member = UserFactory.build(login="iqp_member", status="active")
    db_session.add(member)
    await db_session.flush()
    await db_session.execute(
        text(
            "UPDATE issues SET author_id = CASE WHEN sequence_number = 1 THEN :m ELSE author_id END,"
            " assigned_to_id = CASE WHEN sequence_number = 2 THEN :m END,"
            " on_behalf_of_id = CASE WHEN sequence_number = 3 THEN :m END"
            " WHERE project_key LIKE 'IQPX%' AND sequence_number <= 3"
        ),
        {"m": member.id},
    )
    await _analyze(db_session, "issues")
    sql = (
        f"SELECT id FROM issues WHERE assigned_to_id = {member.id} OR on_behalf_of_id = {member.id}"
        f" OR author_id = {member.id}"
    )
    used = await _indexes_used(db_session, sql, "issues")
    assert {"ix_issues_on_behalf_of_id", "ix_issues_author_id", "ix_issues_assigned_to_id"} <= used, used


async def test_deleting_an_api_key_clears_its_journals_through_the_partial_index(db_session, issue_world) -> None:
    from specivo.services.api_key_service import ApiKeyService

    user_id = await db_session.scalar(text("SELECT id FROM users WHERE login = 'iqp_user'"))
    key, _raw = await ApiKeyService().create_key(db_session, user_id=user_id, name="iqp-key", check_scope_access=False)
    await db_session.execute(
        text("UPDATE journals SET api_key_id = :key WHERE id IN (SELECT id FROM journals ORDER BY id LIMIT 20)"),
        {"key": key.id},
    )
    await _analyze(db_session, "journals")
    await _assert_delete_uses_indexes(db_session, "DELETE FROM api_keys WHERE id = :id", {"id": key.id}, ["journals"])
