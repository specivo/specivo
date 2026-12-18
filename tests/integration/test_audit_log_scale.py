"""The audit log at scale: a default time range, a capped count, and the indexes the reads use.

- Without a start of the range the API and the admin page read the last
  ``AUDIT_LOG_DEFAULT_DAYS`` days; the API names the range it read, the page
  prefills the From date and says so. The API reads the whole history when
  asked about a person or an address, or for ``all_time``.
- The count stops one past ``AUDIT_LOG_COUNT_CAP`` (lowered here) and says it
  is a lower bound (``1000+`` on the page); ``has_more`` and
  ``offset < total_count`` both keep paging past the cap.
- The login lookups and the list order use their indexes, also under the
  generic plans asyncpg's prepared statements get (EXPLAIN of the statement as
  the service builds it, compiled for asyncpg).

Rows are told apart from other tests' by a project id or address of their own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.core.constants import AUDIT_LOG_DEFAULT_DAYS
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import security_audit_service as audit_module
from specivo.services.audit_log_paging import page_statement
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_API = "/api/v1/admin/audit-logs/"


def _row(at: datetime, ip: str = "192.0.2.70", **fields: Any) -> SecurityAuditLog:
    fields.setdefault("details", {})
    fields.setdefault("event_type", AuditEvent.SESSIONS_REVOKED.value)
    row = SecurityAuditLog(ip_address=ip, **fields)
    row.created_at = at
    return row


async def _add(db: AsyncSession, *rows: SecurityAuditLog) -> None:
    db.add_all(rows)
    await db.commit()


def _marks(body: dict[str, Any]) -> list[str]:
    return [i["details"]["m"] for i in body["items"]]


# ---------------------------------------------------------------------------
# Default range
# ---------------------------------------------------------------------------


async def test_api_reads_the_last_days_by_default_and_names_the_range(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    project = 987_101
    now = datetime.now(UTC)
    await _add(
        db_session,
        _row(now - timedelta(days=1), project_id=project, details={"m": "recent"}),
        _row(now - timedelta(days=AUDIT_LOG_DEFAULT_DAYS + 3), project_id=project, details={"m": "older"}),
    )

    body = (await admin_client.get(_API, params={"project_id": project})).json()
    assert _marks(body) == ["recent"]
    assert (body["total_count"], body["total_is_lower_bound"], body["has_more"]) == (1, False, False)
    start = datetime.fromisoformat(body["after"])
    assert abs(start - (now - timedelta(days=AUDIT_LOG_DEFAULT_DAYS))) < timedelta(minutes=1)
    assert body["before"] is None

    # An explicit start reaches further back; all_time has no lower bound at all.
    wider = (
        await admin_client.get(_API, params={"project_id": project, "after": (now - timedelta(days=60)).isoformat()})
    ).json()
    assert _marks(wider) == ["recent", "older"]
    everything = (await admin_client.get(_API, params={"project_id": project, "all_time": "true"})).json()
    assert _marks(everything) == ["recent", "older"]
    assert everything["after"] is None


async def test_api_reads_the_whole_history_of_a_person_or_an_address(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    ip, user_id = "192.0.2.78", 987_102
    old = datetime.now(UTC) - timedelta(days=200)
    await _add(
        db_session,
        _row(old, ip, details={"m": "by-ip"}),
        _row(old, user_id=user_id, details={"m": "by-user"}),
    )

    by_ip = (await admin_client.get(_API, params={"ip_address": ip})).json()
    assert _marks(by_ip) == ["by-ip"]
    assert by_ip["after"] is None
    by_user = (await admin_client.get(_API, params={"user_id": user_id})).json()
    assert _marks(by_user) == ["by-user"]
    assert by_user["after"] is None


async def test_api_default_start_follows_an_explicit_end(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    project = 987_103
    end = datetime(2026, 6, 15, tzinfo=UTC)
    await _add(
        db_session,
        _row(end - timedelta(days=2), project_id=project, details={"m": "inside"}),
        _row(end - timedelta(days=AUDIT_LOG_DEFAULT_DAYS + 1), project_id=project, details={"m": "before-window"}),
    )

    body = (await admin_client.get(_API, params={"project_id": project, "before": end.isoformat()})).json()
    assert _marks(body) == ["inside"]
    assert datetime.fromisoformat(body["after"]) == end - timedelta(days=AUDIT_LOG_DEFAULT_DAYS)


async def test_page_prefills_the_default_start_and_says_so(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    ip = "192.0.2.73"
    now = datetime.now(UTC)
    await _add(
        db_session,
        _row(now - timedelta(hours=2), ip, details={"m": "m-recent"}),
        _row(now - timedelta(days=AUDIT_LOG_DEFAULT_DAYS + 3), ip, details={"m": "m-older"}),
    )

    html = (await admin_client.get("/admin/audit-log/", params={"ip": ip})).text
    assert "m-recent" in html and "m-older" not in html
    assert 'data-testid="audit-default-range"' in html
    assert f"Showing the last {AUDIT_LOG_DEFAULT_DAYS} days" in html

    # A cleared From date means no lower bound, and the hint goes.
    everything = (await admin_client.get("/admin/audit-log/", params={"ip": ip, "date_from": ""})).text
    assert "m-recent" in everything and "m-older" in everything
    assert 'data-testid="audit-default-range"' not in everything


# ---------------------------------------------------------------------------
# Capped count
# ---------------------------------------------------------------------------


async def test_api_count_stops_past_the_cap_and_paging_goes_on(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "AUDIT_LOG_COUNT_CAP", 3)
    project = 987_104
    now = datetime.now(UTC)
    await _add(db_session, *[_row(now - timedelta(minutes=n), project_id=project, details={"n": n}) for n in range(7)])

    def summary(body: dict[str, Any]) -> tuple[int, bool, bool, list[int]]:
        return (
            body["total_count"],
            body["total_is_lower_bound"],
            body["has_more"],
            [i["details"]["n"] for i in body["items"]],
        )

    first = (await admin_client.get(_API, params={"project_id": project, "limit": 2})).json()
    assert summary(first) == (4, True, True, [0, 1])
    # A page past the cap counts to one past its own end: there is a next page.
    deep = (await admin_client.get(_API, params={"project_id": project, "offset": 2, "limit": 2})).json()
    assert summary(deep) == (5, True, True, [2, 3])
    # The last page counts exactly.
    last = (await admin_client.get(_API, params={"project_id": project, "offset": 4, "limit": 3})).json()
    assert summary(last) == (7, False, False, [4, 5, 6])

    # A client paging `while offset < total_count` reads every row.
    seen: list[int] = []
    offset, total = 0, 1
    while offset < total:
        body = (await admin_client.get(_API, params={"project_id": project, "offset": offset, "limit": 2})).json()
        seen += [i["details"]["n"] for i in body["items"]]
        offset, total = offset + 2, body["total_count"]
    assert seen == list(range(7))


async def test_api_count_is_exact_below_the_cap(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    project = 987_105
    now = datetime.now(UTC)
    await _add(db_session, *[_row(now - timedelta(minutes=n), project_id=project) for n in range(3)])

    body = (await admin_client.get(_API, params={"project_id": project})).json()
    assert (body["total_count"], body["total_is_lower_bound"], body["has_more"]) == (3, False, False)


async def test_page_shows_a_lower_bound_and_a_next_page(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "AUDIT_LOG_COUNT_CAP", 3)
    ip = "192.0.2.76"
    now = datetime.now(UTC)
    await _add(db_session, *[_row(now - timedelta(minutes=n), ip) for n in range(6)])

    html = (await admin_client.get("/admin/audit-log/", params={"ip": ip, "per_page": "2"})).text
    assert "1–2 of 3+" in html
    assert 'rel="next"' in html
    # The last page, past the cap, counts exactly and is not "past the end".
    html = (await admin_client.get("/admin/audit-log/", params={"ip": ip, "per_page": "2", "page": "3"})).text
    assert "5–6 of 6" in html
    assert 'data-testid="pagination-past-end"' not in html
    assert 'rel="next"' not in html


# ---------------------------------------------------------------------------
# Indexes the reads use, under a generic plan
# ---------------------------------------------------------------------------


def _literal(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return {True: "true", False: "false", None: "NULL"}[value]
    if isinstance(value, int):
        return str(value)
    if isinstance(value, datetime):
        value = value.isoformat()
    return "'" + str(value).replace("'", "''") + "'"


async def _generic_plan(db: AsyncSession, stmt: Any) -> str:
    """The generic plan of *stmt* compiled for asyncpg, as its prepared statement gets after a few runs.

    ``EXPLAIN (GENERIC_PLAN)`` cannot be sent over asyncpg (the extended protocol wants a value for each
    ``$n``), so the statement is prepared in SQL and explained with ``plan_cache_mode = force_generic_plan``,
    which plans it with the parameters unknown, exactly as a generic plan does.
    """
    compiled = stmt.compile(dialect=db.get_bind().dialect)
    values = [compiled.params[name] for name in compiled.positiontup or []]
    await db.execute(text("SET LOCAL enable_seqscan = off"))
    await db.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
    await db.execute(text(f"PREPARE audit_plan AS {compiled.string}"))
    try:
        args = f"({', '.join(_literal(v) for v in values)})" if values else ""
        rows = await db.execute(text(f"EXPLAIN EXECUTE audit_plan{args}"))
        plan = "\n".join(row[0] for row in rows)
    finally:
        await db.execute(text("DEALLOCATE audit_plan"))
    if values:
        assert "$1" in plan, f"not a generic plan:\n{plan}"
    return plan


async def _partition_indexes(db: AsyncSession, parent_index: str) -> set[str]:
    rows = await db.execute(
        text("SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = to_regclass(:name)"),
        {"name": parent_index},
    )
    names = {name for (name,) in rows}
    assert names, f"{parent_index} has no partition indexes"
    return names


async def test_login_lookups_use_their_indexes(db_session: AsyncSession) -> None:
    await _add(
        db_session,
        _row(datetime.now(UTC), details={"target_login": "Former.Login", "target_user_id": 4242}),
        _row(
            datetime.now(UTC),
            event_type=AuditEvent.LOGIN_FAILURE.value,
            details={"login_hint": "Hinted.Login"},
        ),
    )
    svc = SecurityAuditService()
    assert await svc.login_is_named(db_session, "former.login")
    assert await svc.login_is_named(db_session, "HINTED.login")
    assert not await svc.login_is_named(db_session, "nobody.named")
    assert await svc.former_user_ids(db_session, " FORMER.login ") == [4242]

    target = await _partition_indexes(db_session, "ix_security_audit_target_login")
    hint = await _partition_indexes(db_session, "ix_security_audit_login_hint")
    # The statements login_is_named runs, one per half.
    plan = await _generic_plan(
        db_session, select(SecurityAuditLog.id).where(audit_module._target_login_clause("former.login")).limit(1)
    )
    assert any(name in plan for name in target), plan
    plan = await _generic_plan(
        db_session, select(SecurityAuditLog.id).where(audit_module._login_hint_clause("former.login")).limit(1)
    )
    assert any(name in plan for name in hint), plan
    # The list filter (both halves ORed) uses both.
    plan = await _generic_plan(
        db_session, page_statement([audit_module._names_login_clause("former.login")], offset=0, limit=25)
    )
    assert any(name in plan for name in target) and any(name in plan for name in hint), plan


async def test_list_order_uses_the_time_index(db_session: AsyncSession) -> None:
    indexes = await _partition_indexes(db_session, "ix_security_audit_created_at_id")
    stmt = page_statement(
        [SecurityAuditLog.created_at >= datetime.now(UTC) - timedelta(days=AUDIT_LOG_DEFAULT_DAYS)],
        offset=0,
        limit=25,
    )
    # On a test table of a few rows a bitmap scan and a sort cost the least; on a large one they do not.
    await db_session.execute(text("SET LOCAL enable_bitmapscan = off"))
    plan = await _generic_plan(db_session, stmt)
    assert any(name in plan for name in indexes), plan
    # Read in order from the index: no sort node over the rows (a Merge Append's "Sort Key" is fine).
    assert not any(line.strip().removeprefix("->").strip().startswith("Sort  (") for line in plan.splitlines()), plan
