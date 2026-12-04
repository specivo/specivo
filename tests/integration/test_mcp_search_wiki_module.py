"""``specivo_search`` hides the wiki of a project whose wiki module is off, in every mode.

The world and the leak check are shared with ``test_wiki_module_off_reads``.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools import _search
from tests.integration.link_graph_helpers import issue, rebuild
from tests.integration.wiki_module_off_helpers import (
    A_SLUG,
    A_TITLE,
    B_TITLE,
    TERM,
    WikiWorld,
    a_leaks,
    build_wiki_world,
    wiki_off,
)

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


@pytest.fixture
async def ww(db_session: AsyncSession) -> WikiWorld:
    return await build_wiki_world(db_session, "WMS")


@pytest.mark.parametrize("mode", ["keyword", "semantic", "hybrid"])
async def test_mcp_search_hides_the_switched_off_wiki(db_session, ww, mode):
    for user in (ww.world.reader, ww.world.admin):
        assert A_TITLE in await _search(db_session, user, TERM, mode=mode)

    await wiki_off(db_session, ww.a)

    for user in (ww.world.reader, ww.world.admin):
        for scope in ("all", "wiki"):
            out = await _search(db_session, user, TERM, scope=scope, mode=mode, expand=1)
            assert a_leaks(out) == [], (user.login, mode, scope)
            assert B_TITLE in out
            assert "(1 total)" in out


async def test_mcp_search_expand_brings_no_switched_off_page_back(db_session, ww):
    linking = await issue(
        db_session, ww.world, ww.b, "Heliotrope checklist", f"Read [it](/projects/{ww.a.key}/wiki/{A_SLUG}/)."
    )
    await rebuild(db_session, linking)
    assert A_TITLE in await _search(db_session, ww.world.reader, "heliotrope", mode="keyword", expand=1)

    await wiki_off(db_session, ww.a)

    for user in (ww.world.reader, ww.world.admin):
        out = await _search(db_session, user, "heliotrope", mode="keyword", expand=1)
        assert f"{ww.b.key}-{linking.sequence_number}" in out
        assert A_TITLE not in out
