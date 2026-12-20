"""``specivo_show_issue`` gives the issue's measured agent time in one line (the world of ``test_issue_agent_time``)."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError
from specivo.mcp.server import mcp as mcp_server
from specivo.mcp.tools import _show_issue
from tests.integration.test_issue_agent_time import DAY, build_agent_world, measured
from tests.services.test_ai_spend_reports import World, entry

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_agent_world(db_session)


async def test_mcp_show_issue_line(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a")
    await measured(db, w, w.bob, w.public_issue, [(9.5, 10.2)], session="b")
    await db.commit()
    text = await _show_issue(db, w.mgr, "IATA-1", metadata_only=True)
    assert "Agent time: 1 h 12 min wall clock, 1 h 42 min summed (measured)" in text
    # Bob sees only his own entry.
    assert "Agent time: 42 min wall clock, 42 min summed (measured)" in await _show_issue(
        db, w.bob, "IATA-1", metadata_only=True
    )
    # Eve has no AI usage: no line.
    assert "Agent time:" not in await _show_issue(db, w.eve, "IATA-1", metadata_only=True)


async def test_mcp_show_issue_private_and_unmeasured(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.private_issue, [(9, 10)])
    await entry(db, w.alice, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await db.commit()
    assert "Agent time:" not in await _show_issue(db, w.mgr, "IATA-1", metadata_only=True)
    with pytest.raises(NotFoundError):
        await _show_issue(db, w.carol, "IATA-2", metadata_only=True)
    assert "Agent time: 1 h wall clock, 1 h summed (measured)" in await _show_issue(
        db, w.mgr, "IATA-2", metadata_only=True
    )


async def test_the_setup_guide_mentions_it() -> None:
    assert "Agent time: 54 min wall clock, 1 h 12 min summed (measured)" in (
        mcp_server.tool_help("specivo_show_issue") or ""
    )
