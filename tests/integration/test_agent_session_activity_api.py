"""GET /api/v1/projects/{key}/agent-sessions/{id}/: the session's ``work_activity``.

The same numbers as the session's block in the issue's agent sessions list,
split by issue, only from activity anchored to entries the caller may read.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_activity_world import activity, entry_of, span
from tests.integration.agent_session_world import _usage
from tests.integration.agent_timeline_world import TimelineWorld, build_timeline_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_timeline_world(db_session, "ASR")
    clear_role_cache(db_session)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


async def _detail(client: AsyncClient, world: TimelineWorld, user: User | None = None) -> dict:
    w = world.w
    resp = await client.get(
        f"/api/v1/projects/{w.p.key}/agent-sessions/{w.ws_live.id}/", headers=_auth(user or w.manager)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_session_without_activity_has_none(client: AsyncClient, world: TimelineWorld) -> None:
    assert (await _detail(client, world))["work_activity"] is None


async def test_same_numbers_as_the_issue_list(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    live = await entry_of(db_session, "asr-live")
    db_session.add_all(
        [
            activity(
                live,
                level="names",
                files_changed=2,
                lines_added=11,
                categories={"edit": {"count": 3, "seconds": 90}},
                timeline=[span(40, 30, "edit")],
                details={"commands": [{"name": "pytest", "count": 2, "failed": 0}]},
            ),
            activity(live, thread="s1", thread_kind="subagent", lines_added=4),
        ]
    )
    await db_session.commit()
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    # The ingest rebuilds the read model: the subagent thread becomes a member on the issue.
    await AgentWorkSessionService().rebuild(db_session, w.agent.id, "asr-live")
    await db_session.commit()
    mine = (await _detail(client, world))["work_activity"]
    resp = await client.get(f"/api/v1/issues/{w.pub.display_key}/agent-sessions/", headers=_auth(w.manager))
    assert resp.status_code == 200, resp.text
    block = resp.json()["items"][0]["work_activity"]
    for key in ("totals", "threads", "timeline", "truncated", "segments_omitted"):
        assert mine[key] == block[key], key
    assert "issues" not in block
    assert mine["issues"] == [
        {"issue_id": w.pub.id, "issue_key": w.pub.display_key, "hidden": False, "totals": mine["totals"]}
    ]
    assert mine["totals"]["lines_added"] == 15


async def test_issue_split_lists_each_issue(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    t, w = world, world.w
    on_child = _usage(w.agent, w.p, t.child_issue, "0.10", external_session_id="asr-live")
    db_session.add(on_child)
    await db_session.flush()
    db_session.add_all(
        [activity(await entry_of(db_session, "asr-live"), lines_added=1), activity(on_child, thread="c", lines_added=2)]
    )
    await db_session.commit()
    issues = (await _detail(client, world))["work_activity"]["issues"]
    assert {i["issue_key"] for i in issues} == {w.pub.display_key, t.child_issue.display_key}


async def test_reader_with_own_visibility_gets_none(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(activity(await entry_of(db_session, "asr-live"), lines_added=1))
    await db_session.commit()
    assert (await _detail(client, world, world.dev))["work_activity"] is None
