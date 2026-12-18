"""The conversation partitions on ``/health/`` and on the admin dashboard (no DDL: runs in the normal pass).

The DDL and the status itself against real partitions are in
``test_conversation_partitions.py`` (serial).
"""

from __future__ import annotations

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import conversation_partitions

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_status():
    conversation_partitions.forget_status()
    yield
    conversation_partitions.forget_status()


@pytest.mark.usefixtures("tool_engine")
async def test_health_reads_the_partition_status_from_the_database(unauth_client: AsyncClient) -> None:
    response = await unauth_client.get("/health/")
    assert response.status_code == 200
    data = response.json()
    assert data["database"] == "ok"
    # The shared test database may hold another test's committed conversations: either answer, but a real one.
    assert data["partitions"] in ("ok", "missing", "blocked", "unknown")


@pytest.mark.usefixtures("tool_engine")
async def test_health_is_degraded_but_200_while_next_months_partition_is_missing(
    unauth_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo import main

    async def missing(_session) -> str:
        return "missing"

    async def ok(_session) -> str:
        return "ok"

    monkeypatch.setattr(main, "recent_partition_status", missing)
    response = await unauth_client.get("/health/")
    assert response.status_code == 200  # nothing restarts for it
    data = response.json()
    assert (data["status"], data["database"], data["partitions"]) == ("degraded", "ok", "missing")

    async def blocked(_session) -> str:
        return "blocked"

    monkeypatch.setattr(main, "recent_partition_status", blocked)
    data = (await unauth_client.get("/health/")).json()
    assert (data["status"], data["partitions"]) == ("degraded", "blocked")

    monkeypatch.setattr(main, "recent_partition_status", ok)
    data = (await unauth_client.get("/health/")).json()
    assert data["partitions"] == "ok"
    assert data["status"] == ("ok" if data["redis_memory"] != "high" else "degraded")


@pytest.mark.usefixtures("tool_engine")
async def test_health_says_unknown_when_the_partitions_cannot_be_read(
    unauth_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo import main

    async def broken(_session) -> str:
        raise RuntimeError("catalog unreadable")

    monkeypatch.setattr(main, "recent_partition_status", broken)
    data = (await unauth_client.get("/health/")).json()
    assert (data["database"], data["partitions"]) == ("ok", "unknown")


async def _chat(db_session: AsyncSession) -> None:
    await db_session.execute(
        text("INSERT INTO conv.conversations (project_id, kind, number, lock_version) VALUES (876543, 'chat', 1, 1)")
    )
    await db_session.flush()


async def test_status_is_missing_for_a_kind_in_use_without_partitions(db_session: AsyncSession) -> None:
    from specivo.conversations import api as conversations

    await _chat(db_session)

    assert await conversation_partitions.status(db_session, today=date(2031, 5, 10)) == "missing"
    assert "conv.passages_chat_2031_06" in await conversations.missing_partitions_next_month(
        db_session, today=date(2031, 5, 10)
    )


async def test_the_dashboard_shows_partitions_per_kind_with_estimates_and_sizes(
    admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    await _chat(db_session)  # chat in use, with no partitions yet

    response = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})

    assert response.status_code == 200
    page = response.text
    assert 'data-testid="admin-partitions"' in page
    # Meeting has the partitions the migrations made: months with sizes and the default row.
    meeting = page.split('data-testid="admin-partitions-meeting"', 1)[1].split("</table>", 1)[0]
    assert 'data-testid="admin-partitions-month"' in meeting
    assert 'data-testid="admin-partitions-default"' in meeting
    assert "Bytes" in meeting or "kB" in meeting
    # Chat is in use without partitions: the warning shows.
    chat = page.split('data-testid="admin-partitions-chat"', 1)[1].split("</table>", 1)[0]
    assert 'data-testid="admin-partitions-missing"' in chat
    assert "Next month" in chat


async def test_the_dashboard_still_renders_when_the_partitions_cannot_be_read(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.conversations import api as conversations

    async def broken(_session, **_kwargs):
        raise RuntimeError("catalog unreadable")

    monkeypatch.setattr(conversations, "partition_overview", broken)  # any error, not only a database one
    response = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})
    assert response.status_code == 200
    assert 'data-testid="admin-partitions"' not in response.text


async def test_the_dashboard_names_the_blocked_months(
    admin_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.conversations import api as conversations

    async def blocked(_session, **_kwargs):
        return [conversations.KindPartitions(kind="meeting", in_use=True, blocked_months=[date(2026, 5, 1)])]

    monkeypatch.setattr(conversations, "partition_overview", blocked)
    response = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})
    assert response.status_code == 200
    meeting = response.text.split('data-testid="admin-partitions-meeting"', 1)[1]
    warning = meeting.split('data-testid="admin-partitions-blocked"', 1)[1].split("</p>", 1)[0]
    assert "2026-05" in warning
