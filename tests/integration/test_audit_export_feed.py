"""The audit export feed: NDJSON after a cursor, the safety lag, the projection, who may read it, its own trail.

Other workers write audit rows at the same time, so the rows of a test sit at a time of their own
(a random instant in a past year, in the default partition) and assertions look at those rows only.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.audit_export import Cursor
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

URL = "/api/v1/admin/audit/export/"


def _base_time() -> datetime:
    """A random instant in 2003: no other test writes rows there."""
    return datetime(2003, 1, 1, tzinfo=UTC) + timedelta(seconds=random.randrange(300 * 86400))


async def _rows(db: AsyncSession, base: datetime, count: int, **fields: Any) -> list[SecurityAuditLog]:
    rows = []
    for n in range(count):
        row = SecurityAuditLog(event_type=AuditEvent.LOGIN_FAILURE.value, details={"login_hint": f"user{n}"}, **fields)
        row.created_at = base + timedelta(milliseconds=n)
        rows.append(row)
    db.add_all(rows)
    await db.commit()
    return rows


def _lines(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    parsed = [json.loads(line) for line in text.splitlines()]
    return parsed[:-1], parsed[-1]


async def test_pages_follow_the_cursor_in_order_without_gaps(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    base = _base_time()
    rows = await _rows(db_session, base, 5)
    wanted = [str(r.event_id) for r in rows]

    seen: list[str] = []
    resp = await admin_client.get(URL, params={"since": base.isoformat(), "limit": 2})
    for _ in range(10):
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"].startswith("application/x-ndjson")
        assert resp.headers["x-specivo-audit-feed"] == "1"
        events, trailer = _lines(resp.text)
        seen += [e["event_id"] for e in events if e["event_id"] in wanted]
        assert trailer["feed_version"] == 1
        assert trailer["count"] == len(events) <= 2
        if len(seen) == len(wanted) or not events:
            break
        resp = await admin_client.get(URL, params={"after": trailer["next_cursor"], "limit": 2})

    assert seen == wanted


async def test_event_envelope(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    base = _base_time()
    project = ProjectFactory.build()
    db_session.add(project)
    await db_session.flush()
    row = SecurityAuditLog(
        event_type=AuditEvent.ACCESS_DENIED.value,
        user_id=admin_client.state.user.id,
        project_id=project.id,
        permission="edit_issues",
        resource_type="issue",
        resource_id=7,
        ip_address="192.0.2.50",
        request_id="req-1",
        details={"permission": "edit_issues"},
    )
    row.created_at = base
    db_session.add(row)
    await db_session.commit()

    resp = await admin_client.get(URL, params={"since": base.isoformat(), "limit": 1})
    [event], _ = _lines(resp.text)

    assert event["event_id"] == str(row.event_id)
    assert event["schema_version"] == 1
    assert event["type"] == "access_denied"
    assert event["category"] == "access"
    assert event["occurred_at"].endswith("Z")
    assert event["project"] == {"id": project.id, "key": project.key}
    assert event["resource"] == {"type": "issue", "id": 7}
    assert event["actor"]["type"] == "user"
    assert event["actor"]["login"] == admin_client.state.user.login
    assert event["actor"]["channel"] == "web"
    assert event["ip_address"] == "192.0.2.50"
    assert event["request_id"] == "req-1"
    assert "id" not in event  # the numeric id stays internal


async def test_rows_younger_than_the_lag_wait(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    fresh = SecurityAuditLog(event_type=AuditEvent.LOGIN_FAILURE.value, details={}, ip_address="192.0.2.51")
    db_session.add(fresh)
    await db_session.commit()

    resp = await admin_client.get(URL, params={"since": (utcnow() - timedelta(seconds=5)).isoformat()})
    events, trailer = _lines(resp.text)

    assert str(fresh.event_id) not in {e["event_id"] for e in events}
    assert trailer["lag_seconds"] == 30


async def test_an_open_writing_transaction_holds_the_horizon_back(db_session: AsyncSession, db_engine) -> None:
    """A row of a transaction still open may carry an older created_at: nothing after its start is served."""
    from sqlalchemy import text

    from specivo.services.audit_export import _horizon

    async with db_engine.connect() as writer:
        await writer.begin()
        started = await writer.scalar(text("SELECT now()"))
        await writer.scalar(text("SELECT pg_current_xact_id()"))  # holds a transaction id, like a write
        assert await _horizon(db_session) <= started
        await writer.rollback()


async def test_security_profile_leaves_text_out_and_full_keeps_it(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    base = _base_time()
    row = SecurityAuditLog(
        event_type=AuditEvent.SEARCH_QUERY.value,
        details={"query": "salary review", "on_behalf_of": 7, "results": 3, "title": "Plan"},
    )
    row.created_at = base
    db_session.add(row)
    await db_session.commit()

    default = await admin_client.get(URL, params={"since": base.isoformat(), "limit": 1})
    full = await admin_client.get(URL, params={"since": base.isoformat(), "limit": 1, "profile": "full"})

    [secure], _ = _lines(default.text)
    [everything], _ = _lines(full.text)
    assert secure["details"] == {"on_behalf_of": 7, "results": 3}
    assert everything["details"] == {"query": "salary review", "on_behalf_of": 7, "results": 3, "title": "Plan"}


async def test_empty_page_returns_the_same_cursor(admin_client: AsyncClient) -> None:
    cursor = Cursor(datetime(9000, 1, 1, tzinfo=UTC), 1).encode()

    resp = await admin_client.get(URL, params={"after": cursor})

    events, trailer = _lines(resp.text)
    assert events == []
    assert trailer["next_cursor"] == cursor


@pytest.mark.parametrize(
    "params",
    [
        {"after": "not-a-cursor"},
        {"after": "djJ8bm90LWEtdGltZXwx"},  # v2|not-a-time|1
        {"after": Cursor(datetime(2003, 1, 1, tzinfo=UTC), 1).encode(), "since": "2003-01-01T00:00:00Z"},
        {"since": "2003-01-01T00:00:00"},
        {"limit": "0"},
        {"limit": "2001"},
        {"profile": "everything"},
    ],
)
async def test_bad_requests_are_422(admin_client: AsyncClient, params: dict[str, str]) -> None:
    resp = await admin_client.get(URL, params=params)

    assert resp.status_code == 422, resp.text


async def test_only_administrators_read_the_feed(
    auth_client: AsyncClient, agent_client: AsyncClient, client: AsyncClient
) -> None:
    assert (await auth_client.get(URL)).status_code == 403
    assert (await agent_client.get(URL)).status_code == 403
    assert (await client.get(URL)).status_code == 401


async def test_reading_events_writes_one_trail_row_and_idle_polls_write_none(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    base = _base_time()
    await _rows(db_session, base, 2)
    admin_id = admin_client.state.user.id

    resp = await admin_client.get(URL, params={"since": base.isoformat(), "limit": 2})
    _, trailer = _lines(resp.text)
    idle = await admin_client.get(URL, params={"after": Cursor(datetime(9000, 1, 1, tzinfo=UTC), 1).encode()})
    assert idle.status_code == 200

    trail = (
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == AuditEvent.AUDIT_EXPORT_READ.value,
                        SecurityAuditLog.user_id == admin_id,
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(trail) == 1
    assert trail[0].details["count"] == 2
    assert trail[0].details["next_cursor"] == trailer["next_cursor"]
    assert trail[0].details["since"].startswith(base.strftime("%Y-%m-%dT%H:%M:%S"))
    assert trail[0].details["profile"] == "security"
