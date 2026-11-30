"""GET /api/v1/issues/{ref}/agent-sessions/: the ``work_activity`` of each block.

The REST read returns the numbers the Agents tab shows, only for activity
anchored to entries the caller may read, and nothing for a block without any.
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
from tests.integration.agent_timeline_world import TimelineWorld, build_timeline_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_timeline_world(db_session, "AAA")
    clear_role_cache(db_session)


def _auth(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def _url(ref: str) -> str:
    return f"/api/v1/issues/{ref}/agent-sessions/"


async def test_block_without_activity_has_none(client: AsyncClient, world: TimelineWorld) -> None:
    w = world.w
    resp = await client.get(_url(w.pub.display_key), headers=_auth(w.manager))
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["work_activity"] is None


async def test_work_activity_numbers(client: AsyncClient, db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    live = await entry_of(db_session, "aaa-live")
    sha = "ab" * 20
    db_session.add_all(
        [
            activity(
                live,
                level="commits",
                files_changed=2,
                lines_added=10,
                lines_removed=3,
                test_runs=2,
                test_runs_failed=1,
                categories={"edit": {"count": 3, "seconds": 90}, "git": {"count": 1, "seconds": 2}},
                timeline=[span(40, 30, "edit")],
                details={
                    "files": [
                        {"path": "a.py", "edits": 2, "added": 8, "removed": 3},
                        {"path": "b.py", "edits": 1, "added": 2, "removed": 0},
                    ],
                    "files_outside": 0,
                    "commands": [{"name": "git commit", "count": 1, "failed": 0}],
                    "commits": [{"sha": sha, "branch": "feat/x", "subject": "feat: x", "committed_at": None}],
                },
            ),
            activity(
                live,
                level="names",
                thread="s1",
                thread_kind="subagent",
                files_changed=1,
                categories={},
                details={"files": [{"path": "a.py", "edits": 1, "added": 1, "removed": 1}], "agent_type": "Explore"},
            ),
        ]
    )
    await db_session.commit()
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    # The ingest rebuilds the read model: the subagent thread becomes a member on the issue.
    await AgentWorkSessionService().rebuild(db_session, w.agent.id, "aaa-live")
    await db_session.commit()
    resp = await client.get(_url(w.pub.display_key), headers=_auth(w.manager))
    assert resp.status_code == 200, resp.text
    work = resp.json()["items"][0]["work_activity"]
    assert work["source"] == "ai-usage-reporter"
    totals = work["totals"]
    assert totals["rows"] == 2
    assert totals["runs"] == 4 and totals["seconds"] == 92
    # Every row names every file it counted: distinct paths.
    assert (totals["files_changed"], totals["files_distinct"]) == (2, True)
    assert totals["lines_added"] == 10
    assert (totals["test_runs"], totals["test_runs_failed"]) == (2, 1)
    assert [c["name"] for c in totals["commands"]] == ["git commit"]
    assert [(f["path"], f["edits"]) for f in totals["files"]] == [("a.py", 3), ("b.py", 1)]
    assert totals["commits"] == [{"sha": sha, "branch": "feat/x", "subject": "feat: x", "committed_at": None}]
    assert totals["agent_types"] == ["Explore"]
    main, sub = work["threads"]
    assert main["thread_kind"] == "main" and main["thread"] is None
    assert sub["thread_kind"] == "subagent" and sub["agent_type"] == "Explore"
    assert sub["totals"]["commits"] == []
    assert len(main["days"]) == 1
    assert [s["category"] for s in work["timeline"]] == ["edit"]


async def test_nothing_for_a_caller_who_may_not_read_the_entries(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    t, w = world, world.w
    db_session.add(activity(await entry_of(db_session, "aaa-live"), lines_added=4))
    await db_session.commit()
    resp = await client.get(_url(w.pub.display_key), headers=_auth(t.dev))
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["work_activity"] is None
    resp = await client.get(_url(w.pub.display_key), headers=_auth(w.member))
    assert resp.status_code == 403
