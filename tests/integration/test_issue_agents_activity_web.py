"""The Agents tab: the reporter's work activity in a block, next to the steps, at each level.

- ``counts``: chips, file and test numbers, the timeline bar with its list, a thread entry; no names;
- ``names``: commands, MCP servers and files (the first 20, the rest under "Show all");
- ``commits``: short SHA, branch and subject;
- names, paths, branches and subjects are escaped text, never markup or a link;
- a block without activity is unchanged, a reader with ``own`` AI usage visibility sees none;
- the number of queries does not grow with the rows, threads or days.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event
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
    yield await build_timeline_world(db_session, "AAW")
    clear_role_cache(db_session)


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _rebuild(db: AsyncSession, world: TimelineWorld) -> None:
    """Rebuild the read model of the world's client sessions, as the ingest of new activity does."""
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    low = world.w.p.key[:-1].lower()
    for external in (f"{low}-live", f"{low}-sub"):
        await AgentWorkSessionService().rebuild(db, world.w.agent.id, external)
    await db.commit()


async def _tab(client: AsyncClient, world: TimelineWorld, user: User | None = None) -> str:
    w = world.w
    resp = await client.get(
        f"/partials/issues/{w.pub.display_key}/agents/", params={"sub": "0"}, cookies=_cookie(user or w.manager)
    )
    assert resp.status_code == 200, resp.text
    return resp.text


async def test_block_without_activity_is_unchanged(client: AsyncClient, world: TimelineWorld) -> None:
    html = await _tab(client, world)
    assert 'data-testid="agent-block"' in html
    assert 'data-testid="agent-activity"' not in html
    assert 'data-testid="agent-steps"' not in html
    # The steps on this issue or on none: whoami and create_issue; not Q's, not the one naming Q's issue.
    assert html.count('data-testid="as-timeline-row"') == 2


async def test_counts_level(client: AsyncClient, db_session: AsyncSession, world: TimelineWorld) -> None:
    live = await entry_of(db_session, "aaw-live")
    db_session.add(
        activity(
            live,
            files_changed=3,
            lines_added=42,
            lines_removed=7,
            test_runs=4,
            test_runs_failed=1,
            subagents_spawned=2,
            categories={"edit": {"count": 5, "seconds": 300}, "test": {"count": 4, "seconds": 120}},
            timeline=[span(50, 40, "edit"), span(30, 25, "test")],
        )
    )
    await db_session.commit()
    await _rebuild(db_session, world)
    html = await _tab(client, world)
    # Two sections, the steps unchanged in the first.
    assert 'data-testid="agent-steps"' in html
    assert "In Specivo" in html
    assert html.count('data-testid="as-timeline-row"') == 2
    assert "On the agent's machine" in html
    assert "reported by the ai-usage reporter" in html
    assert html.count('data-testid="activity-chip"') >= 2
    assert 'data-category="edit"' in html and 'data-category="test"' in html
    assert "3</span>\n    files changed" in html
    assert "+42" in html and "−7" in html
    assert "1 failed" in html
    assert html.count('class="sp-agent-activity-seg') == 2
    assert 'role="img"' in html
    assert 'data-testid="activity-spans"' in html
    assert 'data-testid="activity-thread" data-kind="main"' in html
    # No names at this level.
    for testid in ("activity-commands", "activity-mcp", "activity-file-list", "activity-commits"):
        assert f'data-testid="{testid}"' not in html


async def test_names_level_lists_commands_servers_and_files(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    live = await entry_of(db_session, "aaw-live")
    files = [{"path": f"src/otter_{i:02d}.py", "edits": 30 - i, "added": i, "removed": 0} for i in range(25)]
    db_session.add(
        activity(
            live,
            level="names",
            files_changed=26,
            details={
                "commands": [
                    {"name": "pytest", "count": 4, "failed": 1},
                    {"name": "git commit", "count": 1, "failed": 0},
                ],
                "mcp_servers": [{"server": "specivo", "count": 6, "seconds": 12}],
                "files": files,
                "files_outside": 1,
            },
        )
    )
    await db_session.commit()
    await _rebuild(db_session, world)
    html = await _tab(client, world)
    assert 'data-testid="activity-commands"' in html
    assert ">pytest</code>" in html and ">git commit</code>" in html
    assert ">specivo</code>" in html
    # One thread: its names are the block's and are listed once.
    # 20 of the 25 files, and "Show more" loading the block's activity again with more of them.
    assert html.count('data-testid="activity-file"') == 20
    assert 'data-testid="activity-files-more"' in html
    assert "Show more (20 of 25 shown)" in html
    block = re.search(r'id="sp-activity-(\d+)"', html).group(1)
    assert f'hx-select="#sp-activity-{block}"' in html
    more = re.search(r'hx-get="([^"]*act_files=40[^"]*)"', html).group(1).replace("&amp;", "&")
    assert f"act={block}" in more
    again = await client.get(more, cookies=_cookie(world.w.manager))
    assert again.status_code == 200
    assert again.text.count('data-testid="activity-file"') == 25
    assert 'data-testid="activity-files-more"' not in again.text
    assert "1 more file outside the repository" in html
    assert 'data-testid="activity-commits"' not in html


async def test_commits_level(client: AsyncClient, db_session: AsyncSession, world: TimelineWorld) -> None:
    live = await entry_of(db_session, "aaw-live")
    sha = "0123456789abcdef0123456789abcdef01234567"
    db_session.add(
        activity(
            live,
            level="commits",
            details={
                "commits": [
                    {"sha": sha, "branch": "feat/otters", "subject": "feat: count otters", "committed_at": None}
                ]
            },
        )
    )
    await db_session.commit()
    await _rebuild(db_session, world)
    html = await _tab(client, world)
    assert 'data-testid="activity-commit"' in html
    assert ">0123456789</code>" in html
    assert f'title="{sha}"' in html
    assert "feat/otters" in html and "feat: count otters" in html


async def test_names_and_subjects_are_escaped_text(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    live = await entry_of(db_session, "aaw-live")
    path = 'src/<img src=x onerror="alert(1)">.py'
    db_session.add(
        activity(
            live,
            level="commits",
            files_changed=1,
            details={
                "files": [{"path": path, "edits": 1, "added": 1, "removed": 0}],
                "commands": [{"name": "<script>", "count": 1, "failed": 0}],
                "agent_type": "<b>x</b>",
                "commits": [
                    {
                        "sha": "f" * 40,
                        "branch": '"><svg onload=alert(2)>',
                        "subject": "<script>alert(3)</script>",
                        "committed_at": None,
                    }
                ],
            },
            thread="t1",
            thread_kind="subagent",
        )
    )
    await db_session.commit()
    await _rebuild(db_session, world)
    html = await _tab(client, world)
    for raw in ("<img src=x", "<script>", "<svg", "<b>x</b>"):
        assert raw not in html
    assert "src/&lt;img src=x onerror=&#34;alert(1)&#34;&gt;.py" in html
    assert "&lt;script&gt;alert(3)&lt;/script&gt;" in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html
    # Paths are never a link target.
    assert 'href="src/' not in html and "href='src/" not in html


async def test_reader_with_own_visibility_sees_no_activity(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(activity(await entry_of(db_session, "aaw-live"), lines_added=5))
    await db_session.commit()
    await _rebuild(db_session, world)
    html = await _tab(client, world, world.dev)
    assert 'data-testid="agent-block"' in html
    assert 'data-testid="agent-activity"' not in html


async def test_member_without_manage_project_gets_no_activity(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    db_session.add(activity(await entry_of(db_session, "aaw-live"), lines_added=5))
    await db_session.commit()
    w = world.w
    resp = await client.get(f"/partials/issues/{w.pub.display_key}/agents/", cookies=_cookie(w.member))
    assert resp.status_code == 403
    assert "agent-activity" not in resp.text


async def _count(client: AsyncClient, db: AsyncSession, url: str, cookies: dict[str, str]) -> tuple[int, str]:
    await client.get(url, cookies=cookies)
    statements: list[str] = []

    def _record(conn, cursor, statement, *args) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            statements.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _record)
    start = time.perf_counter()
    try:
        resp = await client.get(url, cookies=cookies)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    assert resp.status_code == 200, resp.text
    assert time.perf_counter() - start < 30
    return len(statements), resp.text


async def test_query_count_does_not_grow_with_rows_threads_or_days(
    client: AsyncClient, db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    url = f"/partials/issues/{w.pub.display_key}/agents/?sub=0"
    cookies = _cookie(w.manager)
    live = await entry_of(db_session, "aaw-live")
    sub = await entry_of(db_session, "aaw-sub")
    db_session.add(activity(live, level="names", details={"commands": [{"name": "make", "count": 1, "failed": 0}]}))
    await db_session.commit()
    await _rebuild(db_session, world)
    few, html_few = await _count(client, db_session, url, cookies)
    assert 'data-testid="agent-activity"' in html_few

    rows = []
    for days in range(1, 6):
        for thread in ("a", "b", "c"):
            rows.append(
                activity(
                    live,
                    level="commits",
                    thread=thread,
                    thread_kind="subagent",
                    usage_date=live.usage_date - timedelta(days=days),
                    details={"commits": [{"sha": f"{days}{thread}".ljust(40, "0"), "subject": "x"}]},
                )
            )
    rows.append(activity(sub, thread="z", thread_kind="subagent"))
    db_session.add_all(rows)
    await db_session.commit()
    await _rebuild(db_session, world)
    many, html_many = await _count(client, db_session, url, cookies)
    assert html_many.count('data-testid="activity-thread"') == 5
    # Several threads: each opens to its own numbers, and a thread over several days to a row per day.
    assert '<details class="sp-agent-thread" data-testid="activity-thread" data-kind="subagent">' in html_many
    assert html_many.count('data-testid="activity-days"') == 3
    assert many == few, f"{few} vs {many}"
