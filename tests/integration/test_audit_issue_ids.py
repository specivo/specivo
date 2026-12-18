"""``security_audit_logs.issue_ids``: the rule, every write path, and the same answers as the regular expression.

The insert trigger fills the column from the details and the resource
(``specivo.services.audit_issue_refs``). The agent session pages used to find
issue keys and ids in the details with a regular expression on every read;
they now read the column. On the steps world of ``test_agent_session_steps``
(plus rows naming issues in every other shape), each page and REST read gives
the same answer both ways, for a manager, a lead who may not see the private
issue, and an agent acting for that lead; the statements of the column way
read ``issue_ids`` and look for no issue in the details. The regular expression
way is what a row written before the column gets until the backfill reaches
it: ``issue_ids`` NULL and the backfill not finished.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import audit_hold
from specivo.models.issue import IssueRefAlias
from specivo.models.maintenance_job import MaintenanceJob
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import audit_issue_refs
from specivo.services.agent_session_steps import StepWindows, read_step_rows
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService, audit_scope, bounded_log
from tests.integration.test_agent_session_steps import StepsWorld, _api, _get, _rows, sw
from tests.sql_plans import recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_FIXTURES = (sw,)  # the steps world fixture, imported to be used here

#: What only the regular expression way of finding issues runs (wiki pages have a way of their own).
_ISSUE_REGEX = (audit_issue_refs.ISSUE_KEY_RE, audit_issue_refs.DETAIL_ISSUE_IDS)


def _finds_issues_by_regex(sql: str, params: Any) -> bool:
    """The statement looks for issues in the details: one of the patterns is in its text or parameters."""
    values = params.values() if isinstance(params, dict) else params or ()
    return any(pattern in sql or pattern in values for pattern in _ISSUE_REGEX)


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


async def _regex_way(db: AsyncSession, monkeypatch: pytest.MonkeyPatch, sw_: StepsWorld) -> None:
    """Rows written before the column: ``issue_ids`` NULL, and the backfill not finished."""
    monkeypatch.setattr(audit_issue_refs, "_derived", False)
    await db.execute(delete(MaintenanceJob).where(MaintenanceJob.job == audit_issue_refs.JOB_AUDIT_ISSUE_IDS))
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
    client: AsyncClient, db_session: AsyncSession, sw: StepsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _every_shape(db_session, sw)
    sw.tw.agent.works_for_id = sw.tw.lead.id
    await db_session.commit()

    monkeypatch.setattr(audit_issue_refs, "_derived", True)
    with recorded(db_session, "security_audit_logs") as statements:
        by_column = await _answers(client, db_session, sw)
    reading = [sql for sql, _params in statements if "issue_ids" in sql]
    assert reading, "no statement read issue_ids"
    assert not [sql for sql, params in statements if _finds_issues_by_regex(sql, params)]

    await _regex_way(db_session, monkeypatch, sw)
    with recorded(db_session, "security_audit_logs") as statements:
        by_regex = await _answers(client, db_session, sw)
    assert any(_finds_issues_by_regex(sql, params) for sql, params in statements), "the fallback was not used"

    assert by_column == by_regex
    # The lead and the agent acting for it never see the private issue's steps.
    hidden = {e[0] for e in by_column["events manager"][1]} - {e[0] for e in by_column["events lead"][1]}
    assert hidden and set(by_column["events agent for the lead"][1]).isdisjoint(hidden)


async def test_a_row_without_the_column_is_read_with_the_regular_expression_until_the_backfill_finishes(
    db_session: AsyncSession, sw: StepsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    filled = {r.id: r.issues for r in rows}
    await _regex_way(db_session, monkeypatch, sw)
    # Not finished: the rows without the column still name their issues.
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    assert {r.id: r.issues for r in rows} == filled
    # The backfill fills them with the same rule, and finishes: the column alone is read.
    await db_session.execute(
        text(
            "UPDATE security_audit_logs SET issue_ids = security_audit_issue_ids(details, resource_type, resource_id)"
            " WHERE agent_session_id = :w"
        ),
        {"w": sw.window.id},
    )
    monkeypatch.setattr(audit_issue_refs, "_derived", True)
    rows, _total = await read_step_rows(db_session, StepWindows(own=(sw.window.id,)))
    assert {r.id: r.issues for r in rows} == filled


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
    for path in ("direct", "batch", "scope", "held", "raw"):
        assert await stored(path) == expected, path
