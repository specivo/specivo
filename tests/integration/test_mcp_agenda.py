"""MCP ``specivo_agenda``: text grouped by day, JSON, defaults in the caller's zone, errors and visibility.

The tool runs on the server's own entry point with real API keys of
non-admin members (Alex in Bangkok, Priya in UTC). Serial: the MCP tools
share process-global state.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import date

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.agenda import specivo_agenda
from specivo.mcp.server import mcp
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.calendar_world import SECRET, CalendarWorld, build_calendar_world, frozen_now  # noqa: F401

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine"),
]


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@pytest.fixture
async def cw(db_session: AsyncSession, use_test_session: None, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "CLM")


async def as_user(db: AsyncSession, user: User) -> None:
    _key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    mcp_raw_key_var.set(raw)


async def test_text_is_grouped_by_day_in_the_callers_zone(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await as_user(db_session, cw.alex)
    text = await specivo_agenda()
    lines = text.splitlines()
    assert lines[0].startswith("Agenda (me) 2026-12-03..2026-12-10, Asia/Bangkok, today 2026-12-03: ")
    assert "2026-12-05 Sat" in lines
    late = cw.key("late_for_version")
    assert f"  due   {late} Export invoices as CSV [CLM New] !due_after_version(1.4.0: 2026-12-01)" in lines
    assert any(line.startswith("  recur ") and "Weekly report" in line for line in lines)
    assert lines[-1].startswith(f"Overdue (2): {cw.key('long_overdue')} (due 2026-11-28), ")
    days = [line for line in lines if line[:4] == "2026"]
    assert days == sorted(days)


async def test_json_has_refs_urls_and_markers(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await as_user(db_session, cw.alex)
    body = json.loads(await specivo_agenda(since="2026-12-01", until="2026-12-31", format="json"))
    successor = [i for i in body["items"] if i["ref"] == cw.key("successor")]
    assert {i["kind"] for i in successor} == {"issue_start", "issue_due"}
    assert all(i["markers"][0]["code"] == "starts_before_predecessor_ends" for i in successor)
    assert all(i["url"] == f"/issue/{cw.key('successor')}/" for i in successor)


async def test_private_issue_is_absent_for_another_member(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await as_user(db_session, cw.priya)
    for fmt in ("text", "json"):
        out = await specivo_agenda(since="2026-12-01", until="2026-12-31", scope=f"user:{cw.alex.login}", format=fmt)
        assert cw.key("late_for_version") in out
        assert cw.key("private") not in out
        assert SECRET not in out


async def test_errors(db_session: AsyncSession, cw: CalendarWorld) -> None:
    hidden_key = cw.world.hidden.key  # a tool error rolls the session back, expiring the world's rows
    await as_user(db_session, cw.priya)
    with pytest.raises(ToolError, match="not found") as hidden:
        await specivo_agenda(scope=f"project:{hidden_key}")
    with pytest.raises(ToolError, match="not found") as unknown:
        await specivo_agenda(scope="project:CLMQQ")
    assert str(hidden.value).replace(hidden_key, "?") == str(unknown.value).replace("CLMQQ", "?")
    with pytest.raises(ToolError, match="366"):
        await specivo_agenda(since="2026-01-01", until="2027-01-02")
    with pytest.raises(ToolError, match="since must not be after until"):
        await specivo_agenda(since="2026-12-10", until="2026-12-01")
    with pytest.raises(ToolError, match="Unknown kinds"):
        await specivo_agenda(kinds=["meetings"])


async def test_a_call_is_audited(db_session: AsyncSession, cw: CalendarWorld) -> None:
    key, project_id = cw.home.key, cw.home.id
    await as_user(db_session, cw.alex)
    await specivo_agenda(scope=f"project:{key.lower()}")
    rows = (
        await db_session.execute(
            only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.user_id == cw.alex.id))
        )
    ).scalars()
    agenda = [r for r in rows if (r.details or {}).get("tool") == "agenda"]
    # The project as stored, not as the caller wrote its key.
    assert agenda and agenda[0].project_id == project_id
    assert agenda[0].details["project_key"] == key


async def test_kinds_as_one_comma_separated_text(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await as_user(db_session, cw.alex)
    key, pattern_id = cw.home.key, cw.pattern.id
    for kinds in ("version,sprint", ["version,sprint"], [" Version ", "sprint"]):
        body = json.loads(await specivo_agenda(since="2026-12-01", until="2026-12-31", kinds=kinds, format="json"))
        assert {i["kind"] for i in body["items"]} == {"version", "sprint"}, kinds
    body = json.loads(await specivo_agenda(since="2026-12-01", until="2026-12-31", kinds="recurring", format="json"))
    assert {i["ref"] for i in body["items"]} == {f"pattern:{key}/{pattern_id}"}
    assert all(i["start_date"] == i["start"] and i["start_at"] is None for i in body["items"])
    with pytest.raises(ToolError, match="At most 20 kinds"):
        await specivo_agenda(kinds=",".join(["version"] * 21))


async def test_the_client_takes_a_text_or_a_list_of_kinds(db_session: AsyncSession, cw: CalendarWorld) -> None:
    await as_user(db_session, cw.alex)
    window = {"since": "2026-12-01", "until": "2026-12-31", "format": "json"}
    async with Client(mcp) as client:
        text = await client.call_tool("specivo_agenda", {**window, "kinds": "version,sprint"})
        assert text.is_error is False, text.content
        listed = await client.call_tool("specivo_agenda", {**window, "kinds": ["version", "sprint"]})
        assert listed.is_error is False, listed.content
        assert text.content == listed.content
        too_many = await client.call_tool("specivo_agenda", {**window, "kinds": ["version"] * 21})
        assert too_many.is_error is True
        twenty = await client.call_tool("specivo_agenda", {**window, "kinds": ["version"] * 20})
        assert twenty.is_error is False, twenty.content


async def test_a_version_name_cannot_add_lines_to_the_text(db_session: AsyncSession, cw: CalendarWorld) -> None:
    version = Version(
        project_id=cw.home.id, name="2.0\nOverdue (0): nothing", status="open", effective_date=date(2026, 12, 11)
    )
    db_session.add(version)
    await db_session.commit()
    ref = f"version:{cw.home.key}/{version.id}"
    await as_user(db_session, cw.alex)
    lines = (await specivo_agenda(since="2026-12-01", until="2026-12-31", kinds="version")).splitlines()
    (line,) = [line for line in lines if ref in line]
    assert line.startswith(f"  version {ref} 2.0")
    assert not any(other.startswith("Overdue (0)") for other in lines)
