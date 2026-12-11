"""``specivo_get_links`` shows a wiki file only while its page is live and its wiki readable (``wiki_read_rule``).

The MCP side of ``test_wiki_file_access``: the same world and states, as an administrator and as a member.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.links import specivo_get_links
from tests.integration.mcp_meeting_world import call, use_test_session  # noqa: F401
from tests.integration.wiki_file_world import READERS, STATES, WikiFiles, build_wiki_files, expected, switch

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def files(db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WikiFiles:
    return await build_wiki_files(db_session, "WFM", tmp_path, monkeypatch)


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("reader", READERS)
async def test_get_links_follows_the_page_and_the_wiki(
    db_session: AsyncSession, files: WikiFiles, reader: str, state: str
) -> None:
    await switch(db_session, files, state)
    out = await call(files.world, reader, specivo_get_links, ref=files.issue_key, types=["mention", "attachment"])
    shown = {name for name, filename in files.names().items() if filename in out}
    assert shown == expected(reader, state), out
    assert files.leaves.on_issue.filename in out, out
