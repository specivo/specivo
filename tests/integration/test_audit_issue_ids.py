"""``security_audit_logs.issue_ids``: the rule, every write path, and the same answers as the regular expression.

The insert trigger fills the column from the details and the resource
(``specivo.services.audit_issue_refs``). The agent session pages used to find
issue keys and ids in the details with a regular expression on every read;
they now read the column. On the steps world of ``test_agent_session_steps``
(plus rows naming issues in every other shape), each page and REST read gives
the same answer both ways, for a manager, a lead who may not see the private
issue, and an agent acting for that lead. A row without the column (written
before it, or with the trigger off) is read with the regular expression
whatever the backfill job says, so it never drops out of an answer; for a
filled row the statements read ``issue_ids`` and PostgreSQL never runs the
regular expression (``EXPLAIN ANALYZE``: its scans never execute).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import audit_hold
from specivo.models.issue import IssueRefAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_issue_refs
from specivo.services.agent_session_steps import StepWindows, read_step_rows
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService, audit_scope, bounded_log
from tests.integration.test_agent_session_steps import StepsWorld, _api, _get, _rows, sw
from tests.sql_plans import plan_nodes, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_FIXTURES = (sw,)  # the steps world fixture, imported to be used here

#: The aliases of the scans the regular expression way runs (``audit_issue_refs._detail_keys``/``_numbers``).
_REGEX_SCANS = {"detail_strings", "detail_numbers", "named_strings", "named_numbers"}


async def _regex_loops(db: AsyncSession, statements: list[tuple[str, Any]]) -> tuple[int, int]:
    """(regex scans in the plans of *statements*, times any of them ran), by ``EXPLAIN ANALYZE``."""
    connection = await db.connection()
    scans = loops = 0
    for sql, params in statements:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        result = await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)
        plan = result.scalar_one()
        if isinstance(plan, str):
            import json

            plan = json.loads(plan)
        for node in plan_nodes(plan[0]["Plan"]):
            if node.get("Alias") in _REGEX_SCANS:
                scans += 1
                loops += int(node.get("Actual Loops", 0))
    return scans, loops


async def _job_done(db: AsyncSession) -> None:
    """The backfill job says it has finished (rows without the column must still be read right)."""
    await db.execute(
        text(
            "INSERT INTO maintenance_jobs (job, scope, state, params, cursor, stats, processed, total,"
            " total_is_estimate, attempts, started_at, finished_at)"
            " VALUES (:job, 'instance', 'done', '{}', '{}', '{}', 0, 0, false, 1, now(), now())"
            " ON CONFLICT (job, scope) DO UPDATE SET state = 'done'"
        ),
        {"job": audit_issue_refs.JOB_AUDIT_ISSUE_IDS},
    )


async def _stored(db: AsyncSession, row_id: int) -> list[int] | None:
    return await db.scalar(select(SecurityAuditLog.issue_ids).where(SecurityAuditLog.id == row_id))


async def _add(db: AsyncSession, sw_: StepsWorld, minutes: float, details: dict[str, Any], **columns: Any) -> int:
    log = bounded_log(
        {
            "event_type": "resource_access",
            "user_id": sw_.tw.agent.id,
            "project_id": sw_.tw.p.id,
            "agent_session_id": sw_.window.id,
            "details": {"tool": "probe", "source": "mcp", **details},
            "created_at": sw_.now - timedelta(minutes=minutes),
            **columns,
        }
    )
    db.add(log)
    await db.flush()
    return int(log.id)


async def _every_shape(db: AsyncSession, sw_: StepsWorld) -> dict[str, int]:
    """Rows naming issues in every shape the rule knows, inside the steps world's window."""
    first, second, third = sw_.tw.issues[0], sw_.tw.issues[1], sw_.tw.issues[2]
    secret = sw_.tw.secret
    db.add(IssueRefAlias(old_project_key="ASTOLD", old_sequence_number=7, issue_id=second.id))
    await db.flush()
    rows = {
        "target ref": await _add(db, sw_, 41, {"target_ref": f"issue:{second.display_key}"}),
        "lower-case list": await _add(db, sw_, 39, {"keys": [first.display_key.lower(), "NOPE-999999"]}),
        "old key": await _add(db, sw_, 38, {"note": "ASTOLD-7"}),
        "id key": await _add(db, sw_, 37, {"issue_id": secret.id}),
        "id list": await _add(db, sw_, 36, {"issues": [third.id, 3.5, 99_999_999_999, 2_000_000_000]}),
        "nested id": await _add(db, sw_, 34, {"issue": {"pair": [float(first.id)]}}),
        "resource": await _add(db, sw_, 33, {}, resource_type="issue", resource_id=secret.id),
        "no issue": await _add(db, sw_, 32, {"encoding": "UTF-8", "count": 12}),
    }
    await db.commit()
    return rows


async def _without_column(db: AsyncSession, sw_: StepsWorld) -> None:
    """The session's rows lose ``issue_ids``, as rows written before the column (or with the trigger off)."""
    await db.execute(
        update(SecurityAuditLog).where(SecurityAuditLog.agent_session_id == sw_.window.id).values(issue_ids=None)
    )
    await db.commit()


async def _answers(client: AsyncClient, db: AsyncSession, sw_: StepsWorld) -> dict[str, Any]:
    """What the session pages, REST and the Agents tab tell each reader, and the named issues of each step."""
    page = f"{sw_.base}{sw_.main.id}/"
    events = f"/api/v1{sw_.base}{sw_.main.id}/events/"
    tab = f"/api/v1/issues/{sw_.tw.issues[0].display_key}/agent-sessions/"
    out: dict[str, Any] = {}
    for name, reader in (("manager", sw_.tw.manager), ("lead", sw_.tw.lead)):
        out[f"page {name}"] = _rows(await _get(client, page, reader))
        cells = (await _get(client, sw_.base, reader)).split('data-testid="as-child-steps"')[1:]
        out[f"list {name}"] = sorted(c.split(">", 1)[1].split("<")[0] for c in cells)
        data = await _api(client, events, reader)
        out[f"events {name}"] = (data["total_count"], [(i["id"], i["assigned_to"]) for i in data["items"]])
        out[f"tab {name}"] = await _api(client, tab, reader)
    # An agent acting for the lead: its own key, working for the lead.
    resp = await client.get(events, headers={"Authorization": f"Bearer {sw_.raw_key}"})
    assert resp.status_code == 200, resp.text
    out["events agent for the lead"] = (resp.json()["total_count"], [i["id"] for i in resp.json()["items"]])
    rows, total = await read_step_rows(db, StepWindows(own=(sw_.window.id,)))
    out["named"] = (total, sorted((r.id, sorted(r.issues), r.link) for r in rows))
    return out


async def test_the_column_holds_the_issues_each_shape_names(db_session: AsyncSession, sw: StepsWorld) -> None:
    rows = await _every_shape(db_session, sw)
    first, second, third, secret = (*sw.tw.issues[:3], sw.tw.secret)
    assert await _stored(db_session, rows["target ref"]) == [second.id]
    assert await _stored(db_session, rows["lower-case list"]) == [first.id]  # NOPE-999999 names nothing
    assert await _stored(db_session, rows["old key"]) == [second.id]
    assert await _stored(db_session, rows["id key"]) == [secret.id]
    # 3.5 is no id and 99,999,999,999 is out of range; 2,000,000,000 is kept, and names no issue when read.
    assert await _stored(db_session, rows["id list"]) == sorted([third.id, 2_000_000_000])
    assert await _stored(db_session, rows["nested id"]) == [first.id]
    assert await _stored(db_session, rows["resource"]) == [secret.id]
    assert await _stored(db_session, rows["no issue"]) == []


async def test_the_pages_answer_the_same_from_the_column_as_from_the_regular_expression(
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld
) -> None:
    await _every_shape(db_session, sw)
    sw.tw.agent.works_for_id = sw.tw.lead.id
    await _job_done(db_session)
    await db_session.commit()

    with recorded(db_session, "security_audit_logs") as statements:
        by_column = await _answers(client, db_session, sw)
    assert [sql for sql, _params in statements if "issue_ids" in sql], "no statement read issue_ids"
    scans, loops = await _regex_loops(db_session, statements)
    assert scans and loops == 0  # guarded by IS NULL: never run for a filled row

    # The job says done, yet the rows have no column: they are read with the regular expression.
    await _without_column(db_session, sw)
    with recorded(db_session, "security_audit_logs") as statements:
        by_regex = await _answers(client, db_session, sw)
    assert (await _regex_loops(db_session, statements))[1] > 0, "the fallback was not used"

    assert by_column == by_regex
    # The lead and the agent acting for it never see the private issue's steps.
    hidden = {e[0] for e in by_column["events manager"][1]} - {e[0] for e in by_column["events lead"][1]}
    assert hidden and set(by_column["events agent for the lead"][1]).isdisjoint(hidden)


async def test_a_row_without_the_column_names_the_same_issues_whatever_the_job_says(
    db_session: AsyncSession, sw: StepsWorld
) -> None:
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    filled = {r.id: r.issues for r in rows}
    assert any(filled.values())
    await _without_column(db_session, sw)
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    assert {r.id: r.issues for r in rows} == filled  # the job not done
    await _job_done(db_session)
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    assert {r.id: r.issues for r in rows} == filled  # the job done


# ---------------------------------------------------------------------------
# Every write path gets the column
# ---------------------------------------------------------------------------


async def test_every_write_path_fills_the_column(
    db_session: AsyncSession, sw: StepsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = sw.tw.issues[0].display_key
    expected = [sw.tw.issues[0].id]

    def marked(path: str) -> dict[str, Any]:
        return {"tool": "probe", "path": path, "issue_ref": key}

    async def stored(path: str) -> list[int] | None:
        return await db_session.scalar(
            select(SecurityAuditLog.issue_ids).where(SecurityAuditLog.details["path"].astext == path)
        )

    # log_event with no request: a direct insert in the caller's transaction.
    await SecurityAuditService().log_event(db_session, AuditEvent.RESOURCE_ACCESS, details=marked("direct"))
    # The request's audit batch.
    event = {"event_type": "resource_access", "details": marked("batch")}
    await SecurityAuditService.flush_events(db_session, [event])
    # Events recorded outside a request (CLI, jobs).
    from specivo.services.security_audit_service import record_event

    async with audit_scope(db_session):
        record_event(AuditEvent.RESOURCE_ACCESS, details=marked("scope"))
    # The MCP held queue's writer, on a session of its own (here on the test's connection).
    connection = await db_session.connection()
    monkeypatch.setattr(
        "specivo.core.database.get_session_factory",
        lambda: lambda: AsyncSession(bind=connection, expire_on_commit=False),
    )
    await audit_hold._write([{"event_type": "resource_access", "details": marked("held")}])
    # Raw SQL, giving the column a value of its own: replaced.
    await db_session.execute(
        text(
            "INSERT INTO security_audit_logs (event_type, details, issue_ids)"
            " VALUES ('resource_access', CAST(:d AS jsonb), '{1,2,3}')"
        ),
        {"d": '{"path": "raw", "issue_ref": "' + key + '"}'},
    )
    # The throttle sweep's summary rows.
    from specivo.services.audit_throttle_sweep import _store

    assert await _store(db_session, {"event_type": "resource_access", "details": marked("throttle")})
    for path in ("direct", "batch", "scope", "held", "throttle", "raw"):
        assert await stored(path) == expected, path
    # A system event naming no issue (the retention purges): an empty list, never NULL.
    await SecurityAuditService().log_event(
        db_session, AuditEvent.CREDENTIAL_AUDIT_PURGED, user_id=None, details={"path": "system", "deleted": 3}
    )
    assert await stored("system") == []
    unfilled = await db_session.scalar(
        select(SecurityAuditLog.id).where(
            SecurityAuditLog.details.has_key("path"), SecurityAuditLog.issue_ids.is_(None)
        )
    )
    assert unfilled is None


async def test_an_issue_created_in_the_same_unflushed_session_is_resolved(
    db_session: AsyncSession, sw: StepsWorld
) -> None:
    """Outside a request (jobs, CLI, importers) the event is written at once: the issue goes in first."""
    from tests.factories.issue import IssueFactory

    tracker, status, priority = sw.tw.lookups
    seq = int(sw.tw.p.issue_sequence or 0) + 100
    issue = IssueFactory.build(
        project_id=sw.tw.p.id,
        project_key=sw.tw.p.key,
        sequence_number=seq,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=sw.tw.manager.id,
        subject="Created with its event",
    )
    db_session.add(issue)  # not flushed: the event below is the first write
    log = await SecurityAuditService().log_event(
        db_session, AuditEvent.RESOURCE_ACCESS, details={"path": "same-flush", "issue_ref": f"{sw.tw.p.key}-{seq}"}
    )
    assert issue.id is not None
    assert await _stored(db_session, int(log.id)) == [issue.id]

    pending = IssueFactory.build(
        project_id=sw.tw.p.id,
        project_key=sw.tw.p.key,
        sequence_number=seq + 1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=sw.tw.manager.id,
        subject="Created with a batched event",
    )
    db_session.add(pending)
    (batched,) = await SecurityAuditService.flush_events(
        db_session, [{"event_type": "resource_access", "details": {"issue_ref": f"{sw.tw.p.key}-{seq + 1}"}}]
    )
    assert await _stored(db_session, int(batched.id)) == [pending.id]


#: Details in every shape, with what the rule names in them (``first``/``second``: issues, ``alias``: the
#: old key of the second, numbers as they are).
_SHAPES: dict[str, tuple[str, str]] = {
    "key": ('{"issue_ref": "@first"}', "first"),
    "issue: prefix": ('{"target_ref": "issue:@first"}', "first"),
    "lower case": ('{"note": "@first_lower"}', "first"),
    "old key": ('{"note": "ASTOLD-7"}', "second"),
    "nested list": ('{"a": {"b": [["x", "@second"]]}}', "second"),
    "whole float id": ('{"issue_id": @second_id.0}', "second"),
    "fractional id": ('{"issue_id": 7.5}', ""),
    "out of range id": ('{"issues": [99999999999, -4, 0]}', ""),
    "id under another key": ('{"page_id": @first_id}', ""),
    "list details": ('["@first", 3]', "first"),
    "string details": ('"@first"', "first"),
    "long string": ('{"note": "@long"}', ""),
}


@pytest.mark.parametrize("shape", sorted(_SHAPES))
async def test_the_column_equals_the_regular_expression_rule(
    db_session: AsyncSession, sw: StepsWorld, shape: str
) -> None:
    from specivo.services.audit_issue_refs import _regex_issue_ids

    first, second = sw.tw.issues[0], sw.tw.issues[1]
    db_session.add(IssueRefAlias(old_project_key="ASTOLD", old_sequence_number=7, issue_id=second.id))
    await db_session.flush()
    raw, names = _SHAPES[shape]
    details = (
        raw.replace("@first_lower", first.display_key.lower())
        .replace("@first_id", str(first.id))
        .replace("@second_id", str(second.id))
        .replace("@first", first.display_key)
        .replace("@second", second.display_key)
        .replace("@long", "A" * 200 + "-1")
    )
    row_id = await db_session.scalar(
        text(
            "INSERT INTO security_audit_logs (event_type, details) VALUES ('resource_access', CAST(:d AS jsonb))"
            " RETURNING id"
        ),
        {"d": details},
    )
    regex = _regex_issue_ids().subquery("regex_ids")
    by_regex = select(func.coalesce(func.array_agg(regex.c.id), text("'{}'::integer[]"))).scalar_subquery()
    column, rule = (
        await db_session.execute(select(SecurityAuditLog.issue_ids, by_regex).where(SecurityAuditLog.id == row_id))
    ).one()
    expected = {"first": [first.id], "second": [second.id], "": []}[names]
    assert column == expected
    assert sorted(rule) == column
