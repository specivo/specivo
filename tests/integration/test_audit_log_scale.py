"""The audit log at scale: a default time range, a capped count, and the indexes the reads use.

- Without a start of the range the API and the admin page read the last
  ``AUDIT_LOG_DEFAULT_DAYS`` days; the API names the range it read, the page
  prefills the From date and says so. A wider range is still one parameter away.
- The count stops past ``AUDIT_LOG_COUNT_CAP`` (lowered here) and says it is a
  lower bound (``1000+`` on the page), and paging past the cap still works.
- The former-login lookup and the list order use their indexes (EXPLAIN).

Rows are told apart from other tests' by a documentation IP address of their own.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import constants
from specivo.core.constants import AUDIT_LOG_DEFAULT_DAYS
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import security_audit_service as audit_module
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_API = "/api/v1/admin/audit-logs/"


def _row(at: datetime, ip: str, **fields: Any) -> SecurityAuditLog:
    fields.setdefault("details", {})
    row = SecurityAuditLog(event_type=AuditEvent.SESSIONS_REVOKED.value, ip_address=ip, **fields)
    row.created_at = at
    return row


async def _add(db: AsyncSession, *rows: SecurityAuditLog) -> None:
    db.add_all(rows)
    await db.commit()


# ---------------------------------------------------------------------------
# Default range
# ---------------------------------------------------------------------------


async def test_api_reads_the_last_days_by_default_and_names_the_range(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    ip = "192.0.2.71"
    now = datetime.now(UTC)
    await _add(
        db_session,
        _row(now - timedelta(days=1), ip, details={"m": "recent"}),
        _row(now - timedelta(days=AUDIT_LOG_DEFAULT_DAYS + 3), ip, details={"m": "older"}),
    )

    body = (await admin_client.get(_API, params={"ip_address": ip})).json()
    assert [i["details"]["m"] for i in body["items"]] == ["recent"]
    assert body["total_count"] == 1
    assert body["total_is_lower_bound"] is False
    start = datetime.fromisoformat(body["after"])
    assert abs(start - (now - timedelta(days=AUDIT_LOG_DEFAULT_DAYS))) < timedelta(minutes=1)
    assert body["before"] is None

    # An explicit start reaches further back.
    wider = (
        await admin_client.get(_API, params={"ip_address": ip, "after": (now - timedelta(days=60)).isoformat()})
    ).json()
    assert [i["details"]["m"] for i in wider["items"]] == ["recent", "older"]


async def test_api_default_start_follows_an_explicit_end(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    ip = "192.0.2.72"
    end = datetime(2026, 6, 15, tzinfo=UTC)
    await _add(
        db_session,
        _row(end - timedelta(days=2), ip, details={"m": "inside"}),
        _row(end - timedelta(days=AUDIT_LOG_DEFAULT_DAYS + 1), ip, details={"m": "before-window"}),
    )

    body = (await admin_client.get(_API, params={"ip_address": ip, "before": end.isoformat()})).json()
    assert [i["details"]["m"] for i in body["items"]] == ["inside"]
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


async def test_api_count_stops_at_the_cap_and_paging_goes_on(
    admin_client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, "AUDIT_LOG_COUNT_CAP", 3)
    ip = "192.0.2.74"
    now = datetime.now(UTC)
    await _add(db_session, *[_row(now - timedelta(minutes=n), ip, details={"n": n}) for n in range(7)])

    first = (await admin_client.get(_API, params={"ip_address": ip, "limit": 2})).json()
    assert (first["total_count"], first["total_is_lower_bound"]) == (3, True)
    assert [i["details"]["n"] for i in first["items"]] == [0, 1]

    # A page past the cap counts to its own end and one past it: there is a next page.
    deep = (await admin_client.get(_API, params={"ip_address": ip, "offset": 2, "limit": 2})).json()
    assert (deep["total_count"], deep["total_is_lower_bound"]) == (4, True)
    assert [i["details"]["n"] for i in deep["items"]] == [2, 3]

    # The last page counts exactly.
    last = (await admin_client.get(_API, params={"ip_address": ip, "offset": 4, "limit": 3})).json()
    assert (last["total_count"], last["total_is_lower_bound"]) == (7, False)
    assert [i["details"]["n"] for i in last["items"]] == [4, 5, 6]


async def test_api_count_is_exact_below_the_cap(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    ip = "192.0.2.75"
    now = datetime.now(UTC)
    await _add(db_session, *[_row(now - timedelta(minutes=n), ip) for n in range(3)])

    body = (await admin_client.get(_API, params={"ip_address": ip})).json()
    assert (body["total_count"], body["total_is_lower_bound"]) == (3, False)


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
# Indexes the reads use
# ---------------------------------------------------------------------------


async def _plan(db: AsyncSession, stmt: Any) -> str:
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    await db.execute(text("SET LOCAL enable_seqscan = off"))
    rows = await db.execute(text(f"EXPLAIN {sql}"))
    return "\n".join(row[0] for row in rows)


async def _partition_indexes(db: AsyncSession, parent_index: str) -> set[str]:
    rows = await db.execute(
        text("SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = to_regclass(:name)"),
        {"name": parent_index},
    )
    return {name for (name,) in rows}


async def test_former_login_lookup_uses_the_target_login_index(db_session: AsyncSession) -> None:
    await _add(
        db_session,
        _row(datetime.now(UTC), "192.0.2.77", details={"target_login": "Former.Login", "target_user_id": 4242}),
    )
    svc = SecurityAuditService()
    assert await svc.login_is_named(db_session, "former.login")
    assert await svc.former_user_ids(db_session, " FORMER.login ") == [4242]

    indexes = await _partition_indexes(db_session, "ix_security_audit_target_login")
    assert indexes, "the target login index has no partition indexes"
    plan = await _plan(
        db_session,
        select(SecurityAuditLog.id).where(audit_module._target_login_clause("former.login")),
    )
    assert any(name in plan for name in indexes), plan
    plan = await _plan(db_session, select(SecurityAuditLog.id).where(audit_module._names_login_clause("former.login")))
    assert any(name in plan for name in indexes), plan


async def test_list_order_uses_the_time_index(db_session: AsyncSession) -> None:
    indexes = await _partition_indexes(db_session, "ix_security_audit_created_at_id")
    assert indexes
    stmt = (
        select(SecurityAuditLog)
        .where(SecurityAuditLog.created_at >= datetime.now(UTC) - timedelta(days=AUDIT_LOG_DEFAULT_DAYS))
        .order_by(SecurityAuditLog.created_at.desc(), SecurityAuditLog.id.desc())
        .limit(25)
    )
    # On a test table of a few rows a bitmap scan and a sort cost the least; on a large one they do not.
    await db_session.execute(text("SET LOCAL enable_bitmapscan = off"))
    plan = await _plan(db_session, stmt)
    assert any(name in plan for name in indexes), plan
    # Read in order from the index: no sort node over the rows (a Merge Append's "Sort Key" is fine).
    assert not any(line.strip().removeprefix("->").strip().startswith("Sort  (") for line in plan.splitlines()), plan
