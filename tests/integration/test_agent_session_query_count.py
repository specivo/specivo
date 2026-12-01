"""The agent session list and page run a fixed number of queries, whatever the number of parents, subagents or issues.

- the list with one parent and with 25 parents of up to 50 subagents each, on the web and over REST;
- a parent's page with 1, 10 and 40 subagents, and a subagent's page.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_tree_world import TreeWorld, build_tree_world, client_session, thread_id
from tests.integration.test_agent_session_activity_web import _count

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: The queries of the list page that are the list's own (the rest are the page frame: user, project,
#: permissions, sidebar). The issue's budget is 10.
LIST_BUDGET = 10


@pytest_asyncio.fixture
async def tw(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_tree_world(db_session, "AQC", issues=16)
    clear_role_cache(db_session)


def _cookie(tw: TreeWorld) -> dict[str, str]:
    return {"access_token": _make_access_token(tw.lead, get_settings())}


async def _frame_queries(client: AsyncClient, db: AsyncSession, tw: TreeWorld) -> int:
    """The queries of the empty list: the page frame, the list's counts and the rebuild marker."""
    count, _html = await _count(client, db, f"/projects/{tw.p.key}/agent-sessions/", _cookie(tw))
    return count


async def test_list_queries_do_not_grow_with_parents_or_subagents(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    url = f"/projects/{tw.p.key}/agent-sessions/"
    frame = await _frame_queries(client, db_session, tw)
    await client_session(db_session, tw, "aqc-0", main_issues=[tw.issues[0]], subagents=[(thread_id(0), tw.issues[1])])
    one, html = await _count(client, db_session, url, _cookie(tw))
    assert html.count('class="sp-asl-parent"') == 1
    for n in range(1, 25):
        await client_session(
            db_session,
            tw,
            f"aqc-{n}",
            main_issues=[tw.issues[n % 15]],
            subagents=[(thread_id(1000 * n + c), tw.issues[c % 15]) for c in range(50 if n < 3 else 3)],
            ago=n,
        )
    many, html = await _count(client, db_session, url, _cookie(tw))
    assert html.count('class="sp-asl-parent"') == 25
    assert html.count('data-testid="as-child"') == 1 + 2 * 50 + 22 * 3
    assert many == one, f"{one} vs {many}"
    # The list's own queries stay within the budget: those beyond the empty page, plus the two the empty
    # page runs too (the counts and the rebuild marker, read until it is seen current).
    assert many - frame + 2 <= LIST_BUDGET, (frame, many)


@pytest.mark.parametrize("subagents", [1, 10, 40])
async def test_page_queries_do_not_grow_with_subagents(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld, subagents: int
) -> None:
    base = await client_session(
        db_session, tw, "aqc-base", main_issues=[tw.issues[0]], subagents=[(thread_id(1), tw.issues[1])]
    )
    reference, _html = await _count(
        client, db_session, f"/projects/{tw.p.key}/agent-sessions/{base.main.id}/", _cookie(tw)
    )
    built = await client_session(
        db_session,
        tw,
        f"aqc-page-{subagents}",
        main_issues=[tw.issues[0]],
        subagents=[(thread_id(5000 + n), tw.issues[n % 15]) for n in range(subagents)],
    )
    count, html = await _count(client, db_session, f"/projects/{tw.p.key}/agent-sessions/{built.main.id}/", _cookie(tw))
    # One page of subagents (20); the heading keeps the total.
    assert html.count('data-testid="as-subagent-row"') == min(subagents, 20)
    assert count == reference, f"{reference} vs {count}"
    child, _html = await _count(
        client, db_session, f"/projects/{tw.p.key}/agent-sessions/{built.subagents[thread_id(5000)].id}/", _cookie(tw)
    )
    assert child <= count


async def test_rest_list_queries_do_not_grow_with_parents_or_subagents(
    client: AsyncClient, db_session: AsyncSession, tw: TreeWorld
) -> None:
    """The REST list builds its rows as the web list does: a fixed number of queries, with or without children."""
    url = f"/api/v1/projects/{tw.p.key}/agent-sessions/"
    empty, _body = await _count(client, db_session, url, _cookie(tw))
    await client_session(db_session, tw, "aqr-0", main_issues=[tw.issues[0]], subagents=[(thread_id(0), tw.issues[1])])
    one, _body = await _count(client, db_session, url, _cookie(tw))
    for n in range(1, 25):
        await client_session(
            db_session,
            tw,
            f"aqr-{n}",
            main_issues=[tw.issues[n % 15]],
            subagents=[(thread_id(2000 * n + c), tw.issues[c % 15]) for c in range(50 if n < 3 else 3)],
            ago=n,
        )
    many, body = await _count(client, db_session, url, _cookie(tw))
    assert '"children_truncated":false' in body.replace(" ", "")
    assert many == one, f"{one} vs {many}"
    # Beyond the empty list: roots, children, links, parents shown, usage, agent time x2, activity.
    assert many - empty <= LIST_BUDGET, (empty, many)
    light, _body = await _count(client, db_session, f"{url}?children=false", _cookie(tw))
    assert light <= many
